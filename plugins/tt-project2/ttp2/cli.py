# SPDX-FileCopyrightText: © 2026 Tenstorrent USA, Inc.
# SPDX-License-Identifier: Apache-2.0
"""ttp2: the command line for the user's chat and for the agents (inside a turn, project and caller come from the environment)."""
from __future__ import annotations

import argparse, contextlib, fcntl, getpass, json, os, plistlib, pwd, re, shlex, shutil, subprocess, sys, time, uuid
from concurrent.futures import ThreadPoolExecutor

from . import budget, daemon, do, engine, ghshim, hold, links, prwatch, relay, report, route, screen, store

WHO = os.environ.get("TTP2_WHO", "")          # set inside a turn: "coordinator" or a stream's name
ENV_PROJECT = os.environ.get("TTP2_PROJECT", "")
YOUR = r"your (yes|no|go|ok|okay|word|call|answer|decision|approval|reply|pick)"
YOURS = re.compile(rf"\b{YOUR}\b|\bwait\w* (on|for) you\b", re.I)     # a decision, put to them
NEW = re.compile(rf"\bif you (say so|agree)|(\b(should|shall|can|may) (i|we)\b|\bwant me to|\bok to|\bdo you want)[^.!\n]*\?|\bwait\w* (on|for) (you|{YOUR})\b", re.I)    # maybe a new one
RELAYED = re.compile(r"\s*[\[@]|.{0,200}?(\brelay|\b(Mac|lead) chat\b|\bthe user\b|\bthe user'?s\b|\bnot typed\b|\bword for word\b|\w's (\w+ )?(note|answer|request|order)\b)", re.I | re.S)
LEAD = re.compile(r"[\d\s:.,*-]*(?:for\s+)?(?:@[\w./-]+[,:*]*(?:\s+|$))*", re.I)     # whom a chat line opens with, also "07:52: @a go", "**@a: ..." and "For @a: ..."


def die(msg: str):
    raise SystemExit(f"ttp2: {msg}")


def resolve(name: str | None) -> str:
    local = list(store.projects())
    if name or ENV_PROJECT or len(local) == 1:
        return name or ENV_PROJECT or local[0]
    die("which project? " + (", ".join(local) if local else "none yet: ttp2 new <name> --root <dir>"))


def text_arg(words: list[str]) -> str:
    if (text := " ".join(words).strip()) in ("", "-"):
        text = sys.stdin.read().strip()
    return text or die("empty message")


def cmd_new(a):
    name = a.name
    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,40}", name):
        die("a project name is letters, digits, '-', '_' or '.'")
    if a.host and a.host != store.host():
        sys.exit(remote(a.host, ["new", name, "--root", a.root] + (["--goal", a.goal] if a.goal else []) + (["--self"] if a.self_ else [])) or cmd_connect(a))
    with store.edited(store.home() / "projects.json", {}) as reg:
        if (store.pdir(name) / "project.json").exists():
            die(f"{name} exists already")
        root = os.path.abspath(os.path.expanduser(a.root))
        if not os.path.isdir(root):
            die(f"no such folder: {root}")
        reg[name] = {"root": root}
    d = store.pdir(name)
    store.write_json(d / "project.json", {"name": name, "root": root, "created": store.now(), "links": {}, **({"self": True} if a.self_ else {})})
    (d / "CHARTER.md").write_text((store.LIB / "prompts" / "CHARTER.template.md").read_text().replace("{name}", name).replace("{goal}", a.goal or "(the user has not said yet: ask in chat)"))
    store.write_json(store.agent_path(name, "coordinator"), {
        "name": "coordinator", "role": "coordinator", **route.load()["roles"]["coordinator"], "cwd": root, "session": str(uuid.uuid4()),
        "started": False, "status": "idle", "inbox": [], "cursor": 0, "created": store.now(), "turns": 0, "usd": 0})
    if a.goal:
        store.chat(name, WHO or "user", "say", a.goal)
        store.event(name, "user", f"New project. The {WHO or 'user'}'s goal: {a.goal}\nRead {d / 'CHARTER.md'}, plan, and start the streams it needs.")
    print(f"created {name} at {root} on {store.host()}. Charter: {d / 'CHARTER.md'}\ntalk to it: ttp2 say {name} \"...\"   hear it: ttp2 listen {name} --once")


def cmd_connect(a):
    """Reach a project that already runs on another machine from this one."""
    if remote(a.host, ["status", a.name]) != 0:
        die(f"no project {a.name} answered on {a.host}")
    with store.edited(store.home() / "projects.json", {}) as reg:
        reg[a.name] = {"host": a.host}
    print(f"{a.name} on {a.host} is now reachable from here: ttp2 say {a.name} \"...\"")


def cmd_ls(a):
    for name, e in sorted(store.projects().items()):
        if e.get("host") and e["host"] != store.host():
            print(f"{name}: on {e['host']}")
            continue
        cfg, ag = store.read_json(store.pdir(name) / "project.json", {}) or {}, store.agents(name)
        print(f"{name}: {cfg.get('root')}{' [paused]' if cfg.get('paused') else ''}, {len(ag) - 1} streams, running: {', '.join(w for w, x in ag.items() if x['status'] == 'running') or 'nothing'}")
    print(budget.line())


def cmd_pause(a):
    store.project(name := resolve(a.project))           # refuses an unknown one
    with store.edited(store.pdir(name) / "project.json", {}) as cfg:
        cfg["paused"] = a.cmd == "pause"
    print(f"{name}: {'paused: no new turns start; running ones finish' if cfg['paused'] else 'resumed'}")


def spoken_of(name: str, asks: list[dict], text: str) -> tuple[list[dict], bool]:
    """The asks, open or closed, that a message to the user speaks of, and is it clear which: by number, else by the judge, else by its words."""
    bare = re.sub(r"```.*?```|`[^`\n]*`", "", links.plain(text), flags=re.S)
    if ids := {int(n) for span in links.ASK.findall(bare) for n in re.findall(r"\d+", span)}:
        return [q for q in asks if q["id"] in ids], True
    waits = re.search(r"\b(until|(a?wait|pending)\w*)\b[^.\n]*\banswer\b", text, re.I)          # that is an open one
    if got := screen.spoken_of(name, text, [q for q in asks if q["status"] == "open" or not waits and q in asks[-8:]]):
        return [q for q in asks if q["id"] in got[0]], got[1]
    return (own := [q for q in asks if q["status"] == "open" and WHO in (q["who"], "coordinator")] if screen.ASKED.search(bare) else []), len(own) < 2


def cmd_say(a):
    words = list(a.words)
    cfg = store.project(name := resolve(ENV_PROJECT or (words.pop(0) if words and words[0] in store.projects() else None)))
    text = text_arg(words)
    if WHO:                                             # an agent speaks to the user
        head, sep, draft = ghshim.drafts(text).partition("POST to ")        # a draft goes out in the user's name: it ends with the mark
        (head,), asks = links.for_chat(cfg, head, who=f"{name}/{WHO}"), store.read_json(daemon.asks_path(name), []) or []
        hits, clear = spoken_of(name, asks, head)
        m = not hits and YOURS.search(head) or not any(q["status"] == "open" for q in hits) and next(       # a new one, not the closed one quoted
            (m for m in NEW.finditer(head) if not any(m[0].lower() in q["text"].lower() for q in hits)), None)
        if m or not clear:
            die("not sent: it " + (f"puts a decision to the user ({m.group(0)!r})" if m else "speaks of an earlier question") + ". If it is about one of "
                "these, name it (ask #<n>): its full text is then added by itself.\n" + "\n".join(map(report.ask_text, daemon.open_asks(name) if m else hits))
                + "\nIf it is a new decision that could hurt people or that the user kept for themselves: ttp2 ask \"<question, with its options>\" "
                "--default \"<what you will do>\" --harm or --gate \"<their words>\". Otherwise decide yourself and act.")
        lead = {x.lower() for x in re.findall(r"@([\w.-]*\w)", LEAD.match(head)[0])}
        if not (talk := bool(lead) and lead <= store.agents(name).keys()):
            pr_gate(name, head + sep + draft)
        more = "\n\n".join(filter(None, (report.ask_text(q, head) for q in hits)))
        text = "\n\n".join(filter(None, (head.rstrip(), more, sep + draft))) if more else head + sep + draft
        up = WHO != "coordinator" and re.match(LEAD.pattern + r"@coordinator\b", text, re.I) and store.event(name, "note", text, sender=WHO, wake=False)
        held = not (more or sep) and screen.unasked(name, WHO, text, talk=talk)
        row = store.chat(name, WHO, "say", text, **({"held": held} if held else {}))
        return print({"chat": f"sent to the chat side as #{row['id']}: it answers them, not the user. What the user must know: open with \"For the user:\"",
               True: f"kept as #{row['id']} in the chat log (ttp2 chatlog), not shown to the user: they want only answers and final verdicts that need a person. Do not send it again; what the "
                     "coordinator should know goes in your STATE line. If it does answer them or needs them, say so to them (\"you ...\")."}.get(held, f"sent to chat as #{row['id']}"),
              *["for coordinator: with its next turn; to ask it: ttp2 ask"][:bool(up)], *(
                  tell(name, n, text, WHO, asleep=("waiting", "done")[:1 + screen.judges()]) for n in addressed(name, text)[0] if n != WHO), sep="\n")
    by, heard = screen.speaker(text)
    row, own = store.chat(name, by, "say", text, **({"ask": a.ask} if a.ask else {})), by == "chat"
    if own:
        print("Taken as this chat's own words, not the user's. If they are the user's, send them again opening with: From the user:")
    if a.ask:
        q = (now := not own and daemon.close_ask(name, a.ask, "answered", text)) or next(
            (q for q in store.read_json(daemon.asks_path(name), []) or [] if q["id"] == a.ask), None) or die(f"no ask #{a.ask} (ttp2 asks {name} --all)")
        with store.on(q.get("job")):
            daemon.deliver(name, q["who"], f"{'On' if own else 'The user answered'} ask #{a.ask}{', which was closed already' * (not now and q['status'] != 'open')}: {heard}", sender=by, items=q.get("items"))
        print(f"{'answer' if now else 'message'} to ask #{a.ask} sent to {q['who']}{'; the ask still waits for the user' * (own and q['status'] == 'open')}")
    elif a.to:
        print(f"sent (#{row['id']}), {tell(name, a.to, heard, by)}")
    else:
        to, more = addressed(name, text)
        told = [tell(name, n, heard, by) for n in to]
        wake = more and screen.must_act(name, text, by, "coordinator", [])[0] or any(daemon.busy(name, n) and screen.pressing(name, text, n) for n in to)
        store.event(name, "message" if own else "user", f"(given to {', '.join(to)} already) " * bool(to) + heard, wake=wake, chat=row["id"], sender=by if own else None)
        print(f"sent (#{row['id']}){'; the coordinator answers in the chat' * wake}", *told, sep="\n")


def addressed(name: str, text: str) -> tuple[list[str], bool]:
    """The streams a chat line opens with ("@a @b ...") that can take it, and is it for the coordinator too: nobody named, or anyone else."""
    at, agents = lambda s: dict.fromkeys(x.lower() for x in re.findall(r"(?<![\w.])@([\w.-]*\w)", s)), store.agents(name)  # noqa: E731
    lead = at(LEAD.match(text)[0])
    to = [n for n in lead if n != "coordinator" and agents.get(n, {}).get("status", "stopped") != "stopped"]
    return to, not to or bool((lead.keys() | at(text).keys() & agents.keys()) - set(to))


def tell(name: str, who: str, text: str, sender: str, wake: bool = False, asleep: tuple = ("waiting",)) -> str:
    """A word for an agent; what becomes of it. It is judged for a stream that is `asleep` and, where there is a judge, one in a turn; it starts any other."""
    s, up = store.read_json(store.agent_path(name, who)) or {}, who == "coordinator"       # `up`: only a stream's report to it is judged
    awake = not (sender in store.agents(name) and screen.judges()) if up else s.get("status") not in asleep + ("running",) * screen.judges()
    wake, why = (True, "--wake" if wake else f"it is {s.get('status')}, no wake of its own" * (not up)) if wake or awake else \
        screen.must_act(name, text, f"its stream {sender}" if up else sender, "coordinator" if up else "stream", [m["text"] for m in s.get("inbox", [])], "", s.get("state_text") or "")
    if wake is not None:
        wake = daemon.deliver(name, who, text, sender=sender, quiet=not wake, soon=wake == "soon") is True or wake
    return f"for {who}: " + ("it reads it at its next own wake, not woken for it" if wake is False else "not sent again" if wake is None else "it reads it within 10 min, with what else comes by then" if wake == "soon"
                             else daemon.busy(name, who) or "it reads it at the start of its next turn") + f" ({why})"


def cmd_note(a):
    """A word from one project's agent to another project on this machine: to its coordinator, or to the stream that asked."""
    (to, _, who), sender = a.project.partition("/"), f"{ENV_PROJECT}/{WHO}"
    if to == ENV_PROJECT or not (store.pdir(to) / "project.json").exists():
        die(f"no other project {to!r} on this machine (ttp2 ls). For one that runs elsewhere, write it in chat as \"For <name>: ...\" and the user's side passes it on.")
    who, agents, text = who or "coordinator", store.agents(to), f"{text_arg(a.words)}\n(answer with: ttp2 note {sender} \"...\")"
    notes = lambda p: [{"to": "coordinator"} | e for e in store.rows(store.pdir(p) / "events.jsonl") if e["kind"] == "note"]  # noqa: E731
    told = max((e["ts"] for e in notes(to) if e["to"] == who and e["sender"].startswith(f"{ENV_PROJECT}/") and e.get("wake", True)), default=0)
    asked = "\n\n".join([screen.ANSWER.sub("", e["text"]) for e in notes(ENV_PROJECT) if e["sender"] == f"{to}/{who}" and e["ts"] > told][-3:])   # still open
    if who != "coordinator" and (st := agents.get(who, {}).get("status", "unknown")) in ("stopped", "unknown"):
        text, who = f"(for {who}, which is {st}) {text}", "coordinator"
    s = agents.get(who, {})
    queued = [m["text"] for m in s.get("inbox", [])] + [e["text"] for e in notes(to) if e["to"] == who == "coordinator" and e["id"] > s.get("cursor", 0)]
    wake, why = (True, "--wake") if a.wake else screen.must_act(to, text, sender, who, queued, asked, s.get("state_text") or "")
    if wake is False and s.get("status") == "done":         # it has no next turn to read it in
        text, who = f"(for {who}, which is done) {text}", "coordinator"
    if wake is not None:
        store.event(to, "note", text, sender=sender, to=who, wake=wake, screen=why)
        if who != "coordinator":
            daemon.deliver(to, who, text, sender=sender, quiet=not wake, soon=wake == "soon")
    print(f"for {to}'s {who}: " + ("woken within 10 min" if wake == "soon" else "woken now" if wake else "goes with its next turn" if wake is not None else "not sent again") + f" ({why})")


def tie(name, who, given=None, instead=""):
    """The open items a new wake is for: those named, else a stream's only one (the coordinator's wakes are mostly for others' work). Says which of the others nothing watches."""
    work, agents = report.items(name, True), store.agents(name)
    own = [n for n, i in work.items() if i["who"] == who]
    if bad := set(given or []) - {0, *own}:
        die(f"--item {min(bad)}: not an open item of {who}. Open: {', '.join(map(str, own)) or 'none'}; 0: for none of them")
    items = sorted({*given} - {0}) if given else own if len(own) == 1 and who != "coordinator" else []
    agents.get(who, {}).update({"status": "waiting", "dangling": 0, instead: None})       # as after this turn; `instead`: the wait it replaces
    print("".join(f"This is for item #{n}" + " (for something else: --item 0)" * (not given) + ".\n" for n in items), end="")
    if left := [f"#{n} ({work[n]['text'][:60]})" for n in own if n not in items and not daemon.covered(name, work[n], work, agents)]:
        print(f"Nothing is set for {', '.join(left)}: 30 minutes of that count as stopped and wake the coordinator. Before you end this turn give each what moves it: `--item <n>,<m>` on a check that "
              "sees them all, or `ttp2 item report <n> \"<why>\"` with `--behind <m>` (it is queued behind item #m) or `--within <minutes to your next report>`.")
    return items


def cmd_ask(a):
    cfg = store.project(name := resolve(None))
    text, default = text_arg(a.words), a.default
    if not (a.harm or a.gate):       # the user decides only what could hurt people, or what they kept for themselves
        if WHO == "coordinator":
            die("not asked: nothing here can hurt people and the user set no gate on it (--gate \"<their words>\"), so decide yourself and act; the user hears the outcome if it needs them")
        daemon.deliver(name, "coordinator", f"{WHO} asks you to decide (the user decides only what could hurt people, or what they gated): "
                       f"{text}\nIts recommendation: {default}\nDecide and tell it: ttp2 stream tell {WHO} --wake \"...\"", sender=WHO)
        print("sent to the coordinator to decide; go on with other work, its answer comes as a message")
        return
    text, default, items = *links.for_chat(cfg, text, default, who=f"{name}/{WHO}"), tie(name, WHO, a.item)
    pr_gate(name, text)
    with store.edited(daemon.asks_path(name), []) as asks:
        q = {"id": max([x["id"] for x in asks], default=0) + 1, "ts": store.now(), "who": WHO, "text": text,
             "default": default, "harm": bool(a.harm), "gate": a.gate, "job": store.job(), "items": items, "status": "open", "posted": store.now()}
        asks.append(q)
    rule = "This one waits for you: " + ("acting without your word could hurt someone." if a.harm else f"you kept it for yourself: {a.gate}")
    store.chat(name, WHO, "ask", f"Ask #{q['id']}: {text}\nMy recommendation: {default}\n{rule}\nTo answer: ttp2 say {name} --ask {q['id']} \"...\"", ask=q["id"])
    print(f"ask #{q['id']} is in the chat. It stays open until the user answers; work on other things.")


def cmd_asks(a):
    asks = store.read_json(daemon.asks_path(name := resolve(a.project)), []) or []
    if not a.close:
        return print("\n".join(report.ask_text(q) for q in asks if q["status"] == "open" or a.all))
    q = next((q for q in asks if q["id"] == a.close and q["status"] == "open"), None) or die(f"ask #{a.close} is not open (ttp2 asks --all)")
    if WHO not in ("", "coordinator", q["who"]):
        die(f"ask #{a.close} is {q['who']}'s: it or the coordinator closes it")
    why, (project, _, n) = a.why or "", a.chat.rpartition("/")
    rows = store.rows(store.pdir(project) / "chat.jsonl") if (project := project or name) in store.projects() else []
    said = a.chat and (next((r["text"] for r in rows if str(r["id"]) == n.lstrip("#") and r["from"] == "user" and r["ts"] > q["ts"] and not RELAYED.match(r["text"])), "")
                       or die(f"chat {a.chat} is not a message in the user's own words, written after ask #{a.close}"))
    if not why or not (said or "://" in why):
        die("give --why \"<reason>\", and the user's words (--chat <their message's number>) or a link in the reason")
    if not daemon.close_ask(name, a.close, "answered" if said else "superseded", f"\"{said}\" (the user, chat {a.chat}; {why})" if said else why):
        die(f"ask #{a.close} was answered just now (ttp2 asks --all)")
    told = f"Ask #{a.close} is closed by {WHO or 'the chat side'}: " + (f"the user wrote \"{said}\" ({why}). Do only what those words allow." if said else
            f"{why}. The user did not answer it: this is no yes, and a step that needs their word still needs it.")
    if WHO != q["who"]:
        with store.on(q.get("job")):
            daemon.deliver(name, q["who"], told, sender=WHO or ("user" if said else "chat"), items=q.get("items"))
    print(told)


HELD = {True: ", not shown", "chat": ", to this chat, not for the user"}


def fmt_chat(r: dict) -> str:
    return f"[#{r['id']} {store.clock(r['ts'])} {r['from']}{'' if r['kind'] == 'say' else ' ' + r['kind']}{HELD.get(r.get('held'), '')}] {r['text']}"


def cmd_listen(a):
    store.project(name := resolve(a.project))
    cur_p = store.pdir(name) / f"listen{'.' + re.sub(r'[^A-Za-z0-9_-]', '_', a.chat) if a.chat else ''}.cursor"
    after = a.after if a.after is not None else int(store.read_json(cur_p, 0) or 0)
    if (age := store.now() - (store.read_json(store.home() / "daemon.json", {}) or {}).get("beat", 0)) > 300:
        print(f"ttp2: warning: the daemon on {store.host()} last ran {store.fmt_age(age)} ago (ttp2 status)", file=sys.stderr)
    t0, here = store.now(), (store.LIB / "VERSION").read_text().strip()
    old = ", ".join(f"{h} has {f['lib']}" for h, f in budget.elsewhere(budget.day_start()).items() if f.get("lib", here) != here)
    # the command below installs what is on GitHub, which a push that waits for the Mac reaches later than this machine
    hub = ["curl", "-sfm", "5", "https://raw.githubusercontent.com/tenstorrent/skills/tt-project2/plugins/tt-project2/VERSION"]
    if old and os.environ.get("SSH_CONNECTION") and subprocess.run(hub, capture_output=True, text=True).stdout.strip() == here and daemon.once(name, f"old:{a.chat}:{old}"):
        print(f"[ttp2, for this chat, not for the user] {old}, here is {here}: its chat hooks miss what is new. If this chat runs there, update it now, then listen again: `d=$(mktemp -d) && "
              "git clone -q --depth 1 -b tt-project2 https://github.com/tenstorrent/skills $d && $d/plugins/tt-project2/bin/ttp2 install`", flush=True)
        if a.once:
            return
    while True:
        if new := [r for r in store.rows(store.pdir(name) / "chat.jsonl") if r["id"] > after and r["from"] not in ("user", "chat") and r.get("held") is not True and r.get("chat") in (None, a.chat)]:
            print(*map(fmt_chat, new), sep="\n", flush=True)
            store.write_json(cur_p, after := new[-1]["id"])
        if new and a.once or a.timeout and store.now() - t0 > a.timeout:
            return
        time.sleep(1.0)


def cmd_chatlog(a):
    print(*map(fmt_chat, store.rows(store.pdir(resolve(a.project)) / "chat.jsonl")[-a.n:]), sep="\n")


def cmd_stream(a):
    spec = (classes := route.load()["classes"]).get(a.klass) or classes["code"]
    if WHO and not a.ordered and "fable" in (a.model or a.op == "new" and not a.engine and spec["model"] or "").lower():
        die("a stream runs on Fable only on the user's order: give it with --ordered \"<the user's words, chat #>\"")
    cfg, sender = store.project(name := resolve(a.project)), WHO or "user"
    if a.op == "ls":
        print(report.header(name, cfg))
    elif a.op == "new":
        if not re.fullmatch(r"[a-z0-9][a-z0-9_.-]{0,40}", a.name) or a.name in ("coordinator", "user", "ttp2", "chat"):
            die("a stream name is lowercase letters, digits, '-', '_' or '.'")
        if store.agent_path(name, a.name).exists():
            die(f"stream {a.name} exists: ttp2 stream tell {a.name} \"...\"")
        why = "set by hand" if a.engine or a.model or a.effort else f"default of class '{a.klass}'"
        spec = by_hand(a, spec)
        route.model_cfg(spec["engine"], spec["model"])          # refuses a reserved model
        cwd = os.path.abspath(os.path.expanduser(a.cwd)) if a.cwd else cfg["root"]
        if a.worktree:
            cwd = str(store.home() / "wt" / name / a.name)
            if (r := links.git(cfg["root"], "worktree", "add", "-b", a.branch or f"ttp2/{a.name}", cwd, *([a.base] if a.base else []))).returncode != 0:
                die(f"git worktree failed: {r.stderr.strip()[-300:]}")
        store.write_json(store.agent_path(name, a.name), {"name": a.name, "role": "stream", "goal": text_arg(a.goal), "kind": a.kind or "work", **spec,
            "class": a.klass, "cwd": cwd, "session": str(uuid.uuid4()), "started": False, "status": "idle", "created": store.now(),
            "inbox": [], "turns": 0, "usd": 0, "prs": {}, "ordered": a.ordered})
        daemon.deliver(name, a.name, "Begin.", sender=sender)
        print(f"stream {a.name} started on {spec['engine']}:{spec.get('model')}:{spec.get('effort')} ({why}), in {cwd}")
    elif a.op == "tell":
        by, text = (WHO, text_arg(a.goal)) if WHO else screen.speaker(text_arg(a.goal))
        print(tell(name, a.name, text, by, a.wake))
    elif a.op == "log":
        for m in sorted((m for p in daemon.turn_dir(name).glob(f"*-{a.name}.json") if (m := store.read_json(p))), key=lambda m: m["started"])[-a.n:]:
            print(f"--- {store.clock(m['started'])} {m['status']} ${m.get('usd', 0):.2f} {m.get('error') or ''}\n{m.get('result', '')}\n")
    elif a.op in ("stop", "resume"):
        with store.agent(name, a.name) as ag:
            ag.update({"status": "stopped", "wait": None} if a.op == "stop" else {"status": "idle"} if ag["status"] == "stopped" else {})
        for m in [m for m in daemon.running_turns(name) if a.op == "stop" and m["who"] == a.name]:
            (daemon.turn_dir(name) / f"{m['id']}.stop").touch()      # the daemon reads it: stopped, not failed
            daemon.kill_turn(m)
        a.op == "stop" and do.stop(name, a.name)
        print(f"{a.name}: {a.op} done")
    elif a.op == "set":
        with store.agent(name, a.name) as ag:
            spec = by_hand(a, {k: ag.get(k) for k in ("engine", "model", "effort")})
            route.model_cfg(spec["engine"], spec["model"])
            ag.update({k: getattr(a, k) for k in ("ordered", "kind") if getattr(a, k)})
            engine.hand_over(ag, spec) if a.engine or a.model else ag.update(spec)
        print(f"{a.name}: now {ag['engine']}:{ag.get('model')}:{ag.get('effort')}, kind {ag.get('kind', 'work')}")


def by_hand(a, spec: dict) -> dict:
    """A hand-named engine or model starts with no model or effort of the one it replaces."""
    if m := re.match(r"(claude|codex):(.*)", a.model or ""):
        die(f"name the engine by itself: --engine {m[1]} --model {m[2]}")
    return {**({"engine": spec["engine"], "model": "", "effort": ""} if a.engine or a.model else spec), **{k: getattr(a, k) for k in ("engine", "model", "effort") if getattr(a, k)}}


def cmd_keep(a):
    """A job that outlives the turn that starts it (all else a turn started ends with it): its own capped scope, output in a log."""
    (argv, unit), log = store.scoped(["env", "-u", "TTP2_JOB", "/bin/sh", "-c", a.command], ("keep", ENV_PROJECT, WHO or "user", time.time_ns()), **store.LIMITS), a.log
    p = subprocess.Popen(argv, stdin=subprocess.DEVNULL, stdout=open(log, "ab"), stderr=subprocess.STDOUT, start_new_session=True)
    while argv[0] == "systemd-run" and p.poll() is None and unit not in open(f"/proc/{p.pid}/cgroup").read():
        time.sleep(0.05)                                    # kept once it is in its own scope: before, it would end with this turn
    if p.poll():
        die(f"keep failed: exit {p.returncode}" + f", see {log}" * (log != "/dev/null"))
    print(f"kept: pid {p.pid}, output in {log}. Stop it: kill {p.pid}, or systemctl --user stop {unit}.scope")


def cmd_do(a):
    if a.run:
        return do.run(a.project, a.run)
    if a.on or a.off:
        if WHO not in ("", "coordinator"):
            die("only the user or the coordinator switches hosted work on or off")
        with store.edited(store.pdir(name := resolve(a.project)) / "project.json") as cfg:
            cfg["hosted"] = a.on
        return print(f"{name}: legwork goes to hosted models: {'on' if a.on else 'off'}")
    if not WHO:
        die("do is for agents")
    if WHO != "coordinator" and store.side(store.JOB.get("*")) == "opus" and not a.by_hand:
        die("this job is in the random half that runs without hosted models, to measure what they save: do it yourself")
    m = do.meter(ENV_PROJECT, WHO)
    if a.by_hand:
        if (had := m.exists()) and m.read_bytes()[:1] == b"h":
            die("you went on by hand once already: hand a task over first (ttp2 do \"<task>\"); that opens the next calls, also while it runs")
        had and m.write_bytes(b"h")
        store.append(store.pdir(ENV_PROJECT) / "do.jsonl", {"ts": store.now(), "ev": "by-hand", "who": WHO, "text": a.by_hand})
        return print("noted: go on by hand")
    if not store.project(ENV_PROJECT).get("hosted", True):
        m.unlink(missing_ok=True) or die("hosted work is off in this project: do it yourself")
    print(do.start(ENV_PROJECT, WHO, text_arg(a.words), a.check or "", os.getcwd()))


def cmd_cron(a):
    """A project's scheduled job (crontab: ttp2 cron <name> "<command>"): its own scope, capped like a turn, in ttp2cron.slice so cron
    can never fill the turns' slice. What it leaves running (a detached watcher) stays in that scope, under its cap."""
    os.environ.setdefault("XDG_RUNTIME_DIR", f"/run/user/{os.getuid()}")      # cron sets none; systemd-run finds the user's bus by it
    sys.exit(subprocess.run(store.scoped(["/bin/sh", "-c", a.command], (a.name, time.time_ns()), **store.LIMITS, slice="cron")[0]).returncode)


def cmd_wait(a):
    name, note = resolve(None), a.note or a.when
    if not note or (a.when and not a.cmd):
        die("say what you wait for: --note \"<what>\", or --cmd \"<command that prints the state>\" --when \"<what its output must show>\"")
    if a.when and not screen.judges():
        die("--when needs a judge, and this machine has none (ttp2 secret set jev, or a TT Cloud key): use --cmd with a check that exits 0")
    minutes = a.minutes if a.minutes else (240 if a.when else 60 if a.cmd else None)
    if not minutes or minutes > 24 * 60:
        die("give --minutes (at most 1440). With --cmd it is the time limit, default 60 (240 with --when)")
    if not a.cmd and minutes > 30 and "no command" not in note and ((screen.ask(note, {"job": screen.BY_CLOCK}, 0)[0] or {}).get("job") or 0) >= 0.65:
        die("this waits by the clock for something that runs: if it ends or dies early, nobody sees it. Give --cmd that prints its state and --when; if none can show it, write \"no command can show it\" in the note")
    items = tie(name, WHO, a.item, "wait")
    with store.agent(name, WHO) as ag:
        same = (old := ag.get("wait")) and old.get("was") != "blind" and (old.get("cmd"), old.get("when")) == (a.cmd, a.when or None)     # its clock goes on
        ag["wait"] = {"cmd": a.cmd, "every": (every := min(max(30, a.every), 300)), "next": 0, "deadline": store.now() + minutes * 60, "note": note, "items": items,
                      "job": store.job() if a.cmd or WHO != "coordinator" else []} | ({"when": a.when} if a.when else {}) | {k: old[k] for k in ("seen", "was", "since", "told") if same and k in old}
    print(f"set. End your turn now with 'STATE: waiting - {note}'. You are woken " + (f"when the output of `{a.cmd}` shows that {a.when}, "
          f"or that it broke (read by a judge every {every} s when it changed), or after {minutes:g} min." if a.when else
          f"when `{a.cmd}` exits 0 (checked every {every} s), or after {minutes:g} min." if a.cmd else f"in {minutes:g} min.")
          + (f" It replaces your wait '{old['note']}': an agent has one, so put both ends in one check." if old and old["note"] != note else ""))


def cmd_watch(a):
    """Checks the daemon runs on a period with no model; a new line one prints wakes the coordinator, or the stream --to."""
    with store.edited(store.pdir(name := resolve(a.project)) / "watchers.json", {}) as ws:
        if a.op == "add":
            m, words = re.fullmatch(r"([1-9]\d*)([mhd])", a.every or ""), a.command[a.command[:1] == ["--"]:]
            cmd = words[0] if len(words) == 1 else shlex.join(words)      # one shell line, or words to quote
            if not (m and cmd and re.fullmatch(r"[\w.-]+", a.name or "")) or a.to and a.to not in store.agents(name):
                die("usage: ttp2 watch add <name> --every <n>m|h|d [--to <stream>] -- <shell command>")
            ws[a.name] = {"cmd": cmd, "every": int(m[1]) * {"m": 60, "h": 3600, "d": 86400}[m[2]], "next": 0, "seen": {}, "to": a.to}
        elif a.op == "rm" and ws.pop(a.name, None) is None:
            die(f"no watcher named {a.name}")
    print("\n".join(f"{n}: every {w['every'] // 60} min, to {w.get('to') or 'coordinator'}, " + (f"last ran {store.clock(w['ran'])}, "
                     f"exit {w['code']}" if w.get("ran") else "not run yet") + f": {w['cmd']}" for n, w in sorted(ws.items())) or "no watchers")


def pr_read(url: str) -> dict:
    try:
        return prwatch.read(url)
    except ValueError as e:
        die(f"unknown whether {url} is ready: GitHub could not be read ({e}). Do not call it ready; try again later: ttp2 wait --minutes 20 --note 'GitHub'")


def pr_lacks(name: str, url: str, merge: bool) -> dict:
    """What a PR lacks; dies if that keeps it from being called ready: for a review, not what only a reviewer can clear."""
    if (pr := pr_read(url))["state"] != "OPEN":
        die(f"{url} is {pr['state'].lower()}: there is nothing to be ready for")
    bad = prwatch.lacks(pr, store.agents(name))
    if lines := [f"- {t}" for k, t in bad.items() if merge or not k.startswith("merge")]:
        die(f"{url} is not ready, so do not call it that (\"not ready yet\" may be said). Bring it to pass `ttp2 pr check <url>`:\n" + "\n".join(lines))
    return bad


def pr_gate(name: str, text: str) -> None:
    """Nobody is told that a PR is ready while it is not (user 12-31). One that is gets watched as such until it is merged or closed."""
    if "" in (prs := prwatch.called(text)):
        die("not sent: it calls a PR ready without its link. Write the full link")
    for url, lacks in [*zip(prs, ThreadPoolExecutor().map(lambda u: pr_lacks(name, u, prs[u]), prs))]:     # all of them, before one is marked
        for who in [n for n, x in store.agents(name).items() if url in (x.get("prs") or {})] or [WHO]:
            with store.agent(name, who) as ag:
                ag.setdefault("prs", {}).setdefault(url, {}).update(ready=store.now(), lacks=[*lacks])


def cmd_pr(a):
    url, who = (prwatch.PR.match(a.url) or die(f"not the link of a GitHub pull request: {a.url}"))[0], a.who or WHO
    if a.op == "read":              # for the daemon
        return print(json.dumps(pr_read(url)))
    name = resolve(a.project)
    if a.op == "check":
        return print("\n".join([f"pass, it may be called ready for review: {url}", *pr_lacks(name, url, False).values()]))
    if not who or a.op == "tested" and not (a.commit and a.box and a.log) or a.op == "reviewed" and not (a.commit and a.note):
        die("usage: ttp2 pr watch|unwatch <url> [--who <stream>] | tested <url> --commit <sha> --box <box> --log <link> | reviewed <url> --commit <sha> --note \"<verdict>\"")
    if rec := {"tested": "test", "reviewed": "review"}.get(a.op):
        pr = pr_read(url)
        if len(a.commit) < 7 or not pr["headRefOid"].startswith(a.commit):
            die(f"the head of {url} is {pr['headRefOid']}, not {a.commit}: record what was done on the present one")
        rec = {rec: {"ts": store.now(), "mark": prwatch.marks(pr)[rec], "commit": a.commit, "box": a.box, "log": a.log, "note": a.note}}
    with store.agent(name, who) as ag:
        prs = ag.setdefault("prs", {})
        if a.op == "unwatch" and prs.pop(url, {}).get("ready"):
            die("it was called ready: it is watched until it is merged or closed")
        if a.op != "unwatch":
            prs.setdefault(url, {}).update(rec or {"items": tie(name, who, a.item)})
    print(f"recorded for {url}" if rec else f"{who} stopped watching {url}" if a.op == "unwatch" else f"{who} now watches {url}: new comments, check results and merges arrive as messages")


def cmd_item(a):
    path, most, its = store.pdir(name := resolve(a.project)) / "items.jsonl", 1440 if WHO else 120, report.items(name, a.op == "ls" and not a.all)
    row = {"ts": store.now(), "op": a.op, "who": WHO or "user", "job": store.job()} | ({"due": store.now() + a.within * 60} if a.within else {})
    if a.op == "ls":
        for it in its.values():
            print(f"#{it['id']} [{'done' if it['done'] else 'dropped' if it['dropped'] else 'open'}] {it['who']}, {store.fmt_age(store.now() - it['added'])}: {it['text']}"
                  + (f" -> {it['evidence']}" if it["evidence"] else ""))
        return
    if (a.op == "report" or a.chat and a.op == "add") and not (0 < (a.within or 0) <= most and (a.op == "report" or a.next and a.check) or a.behind and not a.within and WHO and a.op == "report"):
        die(f"give --within <minutes to your next report, at most {most}>" + (" and --next \"<step>\" --check \"<command that shows its state>\"" if a.op == "add" else ", or (a stream) --behind <the open item it waits for>"))
    if a.behind and (a.op != "report" or str(a.behind) == (a.words or [""])[0] or a.behind not in report.items(name, True)):
        die(f"--behind {a.behind}: with `ttp2 item report <n>`, and another item that is open")
    if a.op == "add":
        it = {"who": f"chat {a.chat}" if a.chat else a.who or row["who"]}
        row |= it | {"text": text_arg(a.words) + (f" Next: {a.next}. Check: `{a.check}`" if a.chat else "")}
    else:
        it = its.get(int(a.words[0]) if a.words and a.words[0].isdigit() else die("which item? give its number")) or die(f"no item #{a.words[0]}")
        if a.op in ("reopen", "report", "give") and bool(it["done"] or it["dropped"]) != (a.op == "reopen"):
            die(f"item #{it['id']} is {'open' if a.op == 'reopen' else 'closed'}")
        if a.op == "report" and not WHO and not it["who"].startswith("chat ") or a.op == "give" and a.who not in store.agents(name):
            die(f"item #{it['id']} is {it['who']}'s. Give it to an agent of this project: ttp2 item give <n> --who <stream>")
        row |= {"item": it["id"], "behind": a.behind, "who": a.op in ("reopen", "give") and a.who or row["who"], "evidence": a.op == "give" or a.evidence or a.op in ("reopen", "report") and " ".join(a.words[1:])
                or die("--evidence: the link or commit that shows it (for drop: why); reopen <n> \"<why>\"; report <n> \"<state, next step>\"")}
    got = store.append(path, row)
    print(f"item #{it.get('id') or got['id']} " + (f"kept by {it['who']}, report by {int(row['due'])} ({store.clock(row['due'])})" if a.within else "added" if a.op == "add" else f"queued behind #{a.behind}" if a.behind else a.op))     # hooks/handover.py reads it


def cmd_status(a):
    for n in [a.project] if a.project else ([ENV_PROJECT] if ENV_PROJECT else store.local()):
        print(report.header(n, store.project(n)), "\n")
    d = store.read_json(store.home() / "daemon.json", {}) or {}
    age = store.now() - d.get("beat", 0)
    print(f"daemon: pid {d.get('pid')}, lib {os.path.basename(d.get('lib') or '')}, last beat {store.fmt_age(age)} ago"
          + ("" if age < 300 else "  <- not running?") if d.get("beat") else "daemon: not running (ttp2 daemon install)")


def cmd_budget(a):
    if a.op == "share":
        print(budget.set_share(*a.args))
    elif a.op in ("set", "raise"):
        print(budget.set_base(float(a.args[0])) if a.op == "set" else budget.raise_cap(float(a.args[0]), a.hours, a.why))
    else:
        cfg = budget.load()
        print(f"{budget.line()}\nbase cap ${cfg['daily_usd']:.0f} a day for all projects on every machine, day starts {cfg['day_start']} {cfg['tz']}; benchmarks at "
              f"most {cfg['share']['bench']:.0%}, harness self-work {cfg['share']['self']:.0%}; background work stops at {cfg['work_stop']:.0%} so the user's own "
              f"messages still get answers; project budgets (a yardstick, not a stop; in the last {budget.LAST_STRETCH:.0%} before work stops, projects under theirs go first): "
              + (", ".join(f"{k} {v:.0%}" for k, v in sorted(cfg["projects"].items())) or "none"))


def cmd_route(a):
    cfg = route.load()
    for k, spec in cfg["classes"].items():
        print(f"{k}: {spec['engine']}:{spec.get('model')}:{spec.get('effort')}")
    print(f"plain work (`ttp2 do`, the first look at a wake): {(route.plain() or {}).get('model') or 'no hosted model has room now'}")
    print("".join(f"reserved, never used by ttp2: {m} ({why})\n" for m, why in route.reserved(cfg).items()), end="")


def cmd_bench(a):
    if not 0 <= a.passed <= a.n:
        die("--pass must be between 0 and --n")
    route.model_cfg(a.engine, a.model)                                   # never benchmark a reserved model
    r, why = route.record(a.klass, {"engine": a.engine, "model": a.model, "effort": a.effort or "", "pass": a.passed, "n": a.n, "set": a.set,
                                    "origin": a.origin, "ts": store.now(), "notes": a.notes or "", "secs": a.secs})
    print(f"recorded {a.engine}:{a.model} {a.passed}/{a.n} on {a.set} for class {a.klass}{' (only mechanical routes work)' * (a.klass != 'mechanical')}: {'valid' if r['valid'] else 'NOT VALID, it is not used for routing'} ({why})")


def cmd_hold(a):
    """Machines nobody of ours touches: lent out, reserved or someone else's."""
    with contextlib.nullcontext(hold.holds()) if a.op == "ls" else store.edited(hold.path(), {}) as h:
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
    print("\n".join(f"{n}: {v['why']} (since {store.clock(v['since'], '%m-%d')}, by {v['by']}{', for ' + v['for'] if v.get('for') else ''})"
                    for n, v in sorted(h.items())) or "no machine is on hold")


def cmd_lock(a):
    """Hold a named resource (a box, a device) while a command runs; others wait their turn."""
    a.command = a.command[a.command[:1] == ["--"]:]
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
        f.truncate(0)
        f.write(f"{ENV_PROJECT}/{WHO or 'user'} since {store.clock()}: {shlex.join(a.command)[:150]}\n")
        f.flush()
        sys.exit(subprocess.call(a.command))


def cmd_secret(a):
    """Secrets are typed in by the user and handed to commands by name; they never pass through chat."""
    have = store.read_json(p := store.home() / "secrets.json", {}) or {}
    if a.op == "ls":
        print("\n".join(sorted(have)) or "(none)")
    elif a.op == "set":
        if WHO or not sys.stdin.isatty() or len(a.rest) != 1:
            die("usage, by the user at a terminal: ttp2 secret set <name>   (it asks for the value, hidden)")
        os.umask(0o077)                   # the file is the user's alone
        with store.edited(p, {}) as have:
            have[a.rest[0]] = getpass.getpass(f"{a.rest[0]}: ").strip()
        print(f"stored {a.rest[0]} on {store.host()}")
    else:
        pairs, cmd = (a.rest[:a.rest.index("--")], a.rest[a.rest.index("--") + 1:]) if "--" in a.rest else ([], [])
        if not pairs or not cmd or not all("=" in x for x in pairs):
            die("usage: ttp2 secret run <name>=<ENV_VAR> [...] -- <command>")
        env = dict(os.environ)
        for name, var in (x.split("=", 1) for x in pairs):
            if name not in have:
                die(f"no secret named {name} on {store.host()}: the user runs `ttp2 secret set {name}` there")
            env[var] = have[name]
        sys.exit(subprocess.call(cmd, env=env))


def cmd_push(a):
    """git push that also works on a machine with no GitHub login (the workstation pushes for it)."""
    git = lambda *args: subprocess.run(["git", *args], capture_output=True, text=True).stdout.strip()   # noqa: E731
    top, branch, url = git("rev-parse", "--show-toplevel"), a.branch or git("symbolic-ref", "--short", "-q", "HEAD"), git("remote", "get-url", "--push", a.remote)
    if not top or not url or not branch:
        die(f"not on a branch in a git checkout with a remote named {a.remote}")
    force = ["--force-with-lease"] if a.force else []
    if relay.logged_in(hold.real("gh")) or not url.startswith(("https://github.com/", "git@github.com:")):
        sys.exit(subprocess.call(["git", "push", a.remote, branch, *force]))
    seen = git("rev-parse", "--verify", "-q", f"refs/remotes/{a.remote}/{branch}")   # what a forced push may replace
    # remote branches this one builds on: the workstation takes their history from GitHub, not from here
    merged = git("for-each-ref", "--merged", branch, "--sort=-committerdate", "--count=4", "--format=%(refname:lstrip=3)", f"refs/remotes/{a.remote}").split()
    code, out, err = relay.request("push", {"path": top, "branch": branch, "url": url, "force": a.force, "expect": seen, "bases": [b for b in merged if b not in ("HEAD", branch)][:3]}, wait_s=900)
    if code == 75 and "no GitHub relay answered" in err:
        err = ("ttp2: the workstation has not finished this push in 15 min: still at it (a big repository's first push is slow) or asleep. Do not "
               f"push again yet. Check: `git ls-remote {a.remote} refs/heads/{branch}`, e.g. ttp2 wait --minutes 20 --note 'push of {branch}'\n")
    sys.stdout.write(out)
    sys.stderr.write(err)
    sys.exit(code)


def remote(host: str, argv: list[str], project: str = "") -> int:
    cmd = ["ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=15", "-o", "ServerAliveInterval=30", "-o", "ServerAliveCountMax=4", host, "$HOME/.tt-project2/bin/ttp2 " + shlex.join(argv)]
    if argv[0] not in ("listen", "chatlog"):
        return subprocess.call(cmd)
    wait = 5        # a listener waits for hours: a dropped connection must not end it. Its place is kept on the far side.
    while (r := show(cmd, host, project, argv[0] == "listen")) == 255 and argv[0] == "listen":
        print(f"ttp2: lost the connection to {host}; trying again in {wait} s", file=sys.stderr, flush=True)
        time.sleep(wait)
        wait = min(wait * 2, 300)
    return r


def show(cmd: list[str], host: str, project: str, again: bool) -> int:
    """The far side's chat, each file it names copied here and linked (a path on {host} does not open on the user's Mac)."""
    p, fenced = subprocess.Popen(cmd, stdout=subprocess.PIPE, text=True), False
    for line in iter(p.stdout.readline, ""):
        fenced ^= line.lstrip().startswith("```")
        print(line.rstrip("\n") if fenced else links.fetch(line.rstrip("\n"), host, store.home() / "files" / project, again), flush=True)
    return p.wait()


def cmd_install(a):
    if a.host:
        if subprocess.call(["rsync", "-a", "--delete", "--exclude", "__pycache__", "--exclude", ".pytest_cache",
                            f"{store.LIB}/", f"{a.host}:.tt-project2-incoming/"]) != 0:
            die(f"copy to {a.host} failed")
        sys.exit(subprocess.call(["ssh", a.host, "python3 $HOME/.tt-project2-incoming/bin/ttp2 install"]))
    home = store.home()
    if (home / "lib").resolve() in store.LIB.resolve().parents:
        die("this is the installed copy, so installing it changes nothing. Run the source's own " "script: <source>/plugins/tt-project2/bin/ttp2 install")
    dest = home / "lib" / f"{(version := (store.LIB / 'VERSION').read_text().strip())}-{int(store.now())}"
    shutil.copytree(store.LIB, dest, ignore=shutil.ignore_patterns("__pycache__", ".pytest_cache", "tests"))
    cur = home / "lib" / "current"
    os.symlink(dest, tmp := home / "lib" / f".current.{os.getpid()}")
    os.replace(tmp, cur)
    (wrapper := home / "bin" / "ttp2").parent.mkdir(exist_ok=True)
    wrapper.write_text(f'#!/bin/sh\nexec python3 "{cur}/bin/ttp2" "$@"\n')
    wrapper.chmod(0o755)
    os.makedirs(local := os.path.expanduser("~/.local/bin"), exist_ok=True)
    if os.path.islink(link := os.path.join(local, "ttp2")):
        os.unlink(link)
    if not os.path.exists(link):
        os.symlink(wrapper, link)
    os.chmod(home, 0o700)                 # tokens and secrets live here
    for old in sorted((p for p in (home / "lib").glob("[0-9]*") if p != dest), key=lambda p: p.stat().st_mtime)[:-2]:
        shutil.rmtree(old, ignore_errors=True)
    if not budget.path().exists():
        store.write_json(budget.path(), {"daily_usd": budget.DEFAULT["daily_usd"]})
    subprocess.call([sys.executable, str(dest / "hooks" / "keep_listening.py"), "install", str(cur)])     # the user's chats keep listening
    print(f"ttp2 {version} installed on {store.host()} at {dest}. {budget.line()}\nnext: ttp2 daemon install   (a running daemon moves to the new version by itself within a minute)")


def cmd_daemon(a):
    if a.op == "run":
        return daemon.run()
    exe, path = (home := store.home()) / "bin" / "ttp2", store.tool_path(ours=False)
    if not exe.exists():
        die("run `ttp2 install` first")
    if sys.platform == "darwin":
        plist = os.path.expanduser("~/Library/LaunchAgents/com.tenstorrent.ttp2.plist")
        with open(plist, "wb") as f:
            plistlib.dump({"Label": "com.tenstorrent.ttp2", "ProgramArguments": [str(exe), "daemon", "run"], "EnvironmentVariables": {"PATH": path},
                           "KeepAlive": True, "RunAtLoad": True, "StandardErrorPath": f"{home}/daemon.err", "StandardOutPath": f"{home}/daemon.err"}, f)
        subprocess.call(["launchctl", "bootout", f"gui/{os.getuid()}", plist], stderr=subprocess.DEVNULL)
        r = subprocess.call(["launchctl", "bootstrap", f"gui/{os.getuid()}", plist])
    else:
        os.makedirs(os.path.dirname(unit := os.path.expanduser("~/.config/systemd/user/ttp2.service")), exist_ok=True)
        open(unit, "w").write(f"[Unit]\nDescription=tt-project2 daemon\nStartLimitIntervalSec=0\n\n[Service]\nExecStart={exe} daemon "
                              f"run\nEnvironment=PATH={path}\nRestart=always\nRestartSec=5\nKillMode=mixed\nOOMPolicy=continue\nTasksMax=4096\nMemoryMax=40%\n\n[Install]\nWantedBy=default.target\n")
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
        if (host := reg.get(word, {}).get("host")) and host != store.host():
            sys.exit(remote(host, argv, word))


def options_first(sub, argv: list[str]) -> list[str]:
    """`ttp2 say p --ask 3 yes do it` and `ttp2 say p yes do it --ask 3` must both work, and a message may start with a dash: options go first."""
    s = sub.choices.get(argv[0]) if argv else None
    if s is None or argv[0] in ("lock", "secret"):       # these pass the rest on as a command, untouched
        return argv
    known, opts, words, rest = s._option_string_actions, [], [], argv[1:]
    while rest:
        t = rest.pop(0)
        act = known.get(t.split("=", 1)[0]) if t.startswith("-") else None
        if argv[0] == "stream" and act is None and re.fullmatch(r"--\w[\w-]*(=.*)?", t):
            die(f"ttp2 stream has no option {t.split('=')[0]}. Nothing was sent. If it is part of the text, put `--` before the text.")
        if t == "--":
            words += rest
            break
        (words if act is None else opts).append(t)
        if act and act.nargs != 0 and "=" not in t and rest:
            opts.append(rest.pop(0))
    return [argv[0]] + opts + (["--"] + words if words else [])


def main(argv: list[str] | None = None) -> None:
    argv = list(sys.argv[1:] if argv is None else argv)
    if not WHO and daemon.inside_turn():
        die("this runs inside an agent's turn but without its identity (TTP2_WHO was removed). Refused: the user's commands are the user's.")
    if (os.environ.get("TTP2_HOSTED") or "wake") != "wake" and argv[:1] != ["lock"] and argv[:2] != ["hold", "ls"]:
        die("not for a hosted helper: put it in your last message, the owner does it")
    forward_if_remote(argv)
    p = argparse.ArgumentParser(prog="ttp2", description=__doc__.split("\n")[0])
    sub = p.add_subparsers(dest="cmd", required=True)

    def add(name, fn, help_, *args):
        """An argument is "x", "x?" (may be left out), "x*" (any number), "--x!" (a flag), or one of these with more settings: ("--x", {...})."""
        s = sub.add_parser(name, help=help_)
        s.set_defaults(fn=fn)
        for words, more in (x if isinstance(x, tuple) else (x, {}) for x in args):
            s.add_argument(*words.rstrip("?*!").split(), **{"?": {"nargs": "?"}, "*": {"nargs": "*"}, "!": {"action": "store_true"}}.get(words[-1], {}), **more)
    need, whole, frac, rest = {"required": True}, {"type": int}, {"type": float}, {"nargs": argparse.REMAINDER}
    item = ("--item", {"action": "extend", "type": lambda s: [int(x) for x in s.replace("#", "").split(",")], "help": "n,m: your open items this is for; it covers no other (0: none)"})
    one_of = lambda *ops: ("op", {"choices": list(ops)})  # noqa: E731
    add("new", cmd_new, "create a project", "name", ("--root", need), "--goal", "--host",
        ("--self!", {"dest": "self_", "help": "root is tt-project2's own source: this project reviews and improves the harness daily"}))
    add("connect", cmd_connect, "reach a project that runs on another machine", "name", ("--host", need))
    add("ls", cmd_ls, "projects on this machine")
    for c in ("pause", "resume"):
        add(c, cmd_pause, f"{c} a project", "project?")
    add("say", cmd_say, "user: talk to a project. agent: write to the chat", "words*", ("--ask", {"type": int, "help": "this answers that ask"}), ("--to", {"help": "send straight to one stream"}))
    add("note", cmd_note, "agent: tell another project on this machine something: its coordinator, or <project>/<stream>", "project", "words*",
        ("--wake!", {"help": "it must act before its next turn: wake it now"}))
    add("ask", cmd_ask, "agent: a decision for the user (--harm or --gate); without them it goes to the coordinator", "words*", ("--default", need), item,
        ("--harm!", {"help": "acting without an answer could hurt someone: wait for the user"}),
        ("--gate", {"help": "the user's own words that kept this decision for themselves"}))
    add("asks", cmd_asks, "open questions", "project?", "--all!", ("--why", {"help": "the reason, with a link"}),
        ("--close", {"type": int, "metavar": "N", "help": "agent: it is superseded, or was answered elsewhere"}),
        ("--chat", {"default": "", "help": "the user's message that answers it: [project/]<number>"}))
    add("listen", cmd_listen, "print what the project says in chat", "project?", ("--after", whole), "--once!", ("--timeout", {"type": float, "default": 0}),
        ("--chat", {"help": "a name for this chat: it keeps its own place"}))
    add("chatlog", cmd_chatlog, "the last chat lines", "project?", ("-n", {"type": int, "default": 30}))
    add("stream", cmd_stream, "work streams: new, tell, ls, log, stop, resume, set", one_of("new", "tell", "ls", "log", "stop", "resume", "set"), "name?",
        "goal*", "-p --project", ("--class", {"dest": "klass", "default": "code"}), ("--kind", {"choices": ["work", "bench", "self"]}),
        ("--engine", {"choices": ["claude", "codex"]}), "--model", "--effort", "--cwd", "--worktree!", "--base", "--branch",
        ("-n", {"type": int, "default": 3}), "--ordered", ("--wake!", {"help": "tell: wake it now, unscreened"}))
    add("wait", cmd_wait, "agent: be woken by a check or a timer instead of polling", "--note", "--cmd", ("--every", {"type": int, "default": 60}),
        ("--minutes", frac), ("--when", {"help": "with --cmd: what its output must show, in words; a judge reads it"}), item)
    add("keep", cmd_keep, "agent: start a job that outlives this turn", "command", ("--log", {"default": "/dev/null"}))
    add("do", cmd_do, "agent: hand a scoped piece of legwork to a hosted model with tools in this folder", "words*", ("--check", {"help": "command that must exit 0 when it is done"}),
        ("--by-hand", {"metavar": "WHY", "help": "this legwork needs your own judgement at each step"}), ("--on!", {"help": "user: use hosted models in this project"}),
        ("--off!", {"help": "user: use none"}), "-p --project", ("--run", {"type": int, "help": argparse.SUPPRESS}))
    add("cron", cmd_cron, "a crontab job in its own capped scope: ttp2 cron <name> \"<command>\"", "name", "command")
    add("pr", cmd_pr, "pull requests: what one lacks to be called ready, record its box test or review, watch it", one_of("check", "tested", "reviewed", "watch", "unwatch", "read"), "url", "--who", "-p --project",
        "--commit", "--box", "--log", "--note", item)
    add("item", cmd_item, "the work list: add, give, report, done, drop, reopen, ls. A chat keeps work until the project reaches the box: add \"<goal>\" --chat --next --check --within",
        one_of("add", "give", "report", "done", "drop", "reopen", "ls"), "words*", "--evidence", "--who", "--all!", "-p --project", "--chat", "--next", "--check", ("--within", whole),
        ("--behind", {"type": int, "help": "report: it is queued behind this open item"}))
    add("watch", cmd_watch, "checks run on a period with no model; what they print wakes the coordinator or the stream --to", one_of("add", "rm", "ls"),
        "name?", "--every", "--to", "-p --project", ("command", rest))
    add("status", cmd_status, "what runs, money, asks", "project?")
    add("report", lambda a: print(report.full(a.project or ENV_PROJECT or None, a.days)), "spend, deliveries and waste", "project?", ("--days", {"type": float, "default": 1}))
    add("budget", cmd_budget, "the spend cap: show, set, raise", ("op?", {"default": "show", "choices": ["show", "set", "raise", "share"]}), "args*",
        ("--hours", {"type": float, "default": 0}), ("--why", {"default": ""}))
    add("route", cmd_route, "which model does which work")
    add("bench", cmd_bench, "record a benchmark result for routing", one_of("record"), ("--class", {"dest": "klass", **need}), ("--engine", need), ("--model", need),
        "--effort", ("--pass", {"dest": "passed", **whole, **need}), ("--n", {**whole, **need}), ("--set", need), ("--origin", {"default": ""}),
        "--notes", ("--secs", {"type": float, "help": "measured seconds per case"}))
    add("lock", cmd_lock, "hold a shared resource while a command runs", ("--wait", {"type": int, "default": 3600}), ("--probe!", {"help": "exit 0 free, 75 held"}), "resource", ("command", rest))
    add("hold", cmd_hold, "machines nobody of ours touches: add <names> --why [--user | --for <borrower project>], ls, rm", one_of("add", "rm", "ls"),
        "names*", "--why", ("--for", {"dest": "for_"}), ("--user!", {"help": "placed on the user's word: only the user lifts it"}))
    add("secret", cmd_secret, "secrets: set (typed by the user), ls, run <name>=<ENV_VAR> -- <command>", one_of("set", "ls", "run"), ("rest", rest))
    add("push", cmd_push, "git push, through the workstation when this machine has no GitHub login", ("remote?", {"default": "origin"}), "branch?", "--force!")
    add("install", cmd_install, "install this copy here or on --host", "--host")
    add("daemon", cmd_daemon, "run, install", one_of("run", "install"))
    add("gh-spool", relay.cmd_spool, argparse.SUPPRESS, one_of("pull", "put", "budget"))
    a = p.parse_args(options_first(sub, argv))
    if a.cmd == "budget" and a.op != "show" and (len(a.args) != 1 + (a.op == "share") or (a.op == "raise" and not a.why)):
        die("usage: ttp2 budget set <usd> | raise <usd> --hours <n> --why <reason> | share <project> <fraction|off>")
    if a.fn in (cmd_note, cmd_ask, cmd_wait) and not WHO:
        die(f"{a.fn.__name__[4:]} is for agents. To talk to a project: ttp2 say <project> \"...\"")
    a.fn(a)
