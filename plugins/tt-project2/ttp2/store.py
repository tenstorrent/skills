# SPDX-FileCopyrightText: © 2026 Tenstorrent USA, Inc.
# SPDX-License-Identifier: Apache-2.0
"""State on disk: plain JSON and JSON-lines files under one home directory. Layout (HOME is ~/.tt-project2, or $TTP2_HOME):
  budget.json  ledger.jsonl  projects.json  models.json  daemon.json
  projects/<name>/project.json  CHARTER.md  chat.jsonl  events.jsonl  items.jsonl
  projects/<name>/agents/<who>.json     one per agent: "coordinator" or a stream name
  projects/<name>/turns/<id>.{json,out,err,exit}"""
from __future__ import annotations

import contextlib, datetime, fcntl, json, os, random, re, shutil, socket, subprocess, time, zoneinfo
from pathlib import Path

LIB = Path(__file__).resolve().parent.parent


def home() -> Path:
    return Path(os.environ.get("TTP2_HOME") or "~/.tt-project2").expanduser().absolute()


def now() -> float:
    return time.time()


def host() -> str:
    return socket.gethostname().split(".")[0]


def read_json(path, default=None):
    with contextlib.suppress(OSError, ValueError), open(path) as f:
        return json.load(f)
    return default


def write_json(path, obj) -> None:
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.{os.getpid()}.tmp")
    with open(tmp, "w") as f:
        json.dump(obj, f, indent=1, sort_keys=True)
        f.write("\n")
    os.replace(tmp, path)


@contextlib.contextmanager
def locked(path):
    """An exclusive lock for a read-modify-write of one file."""
    Path(path).parent.mkdir(parents=True, exist_ok=True)
    with open(f"{path}.lock", "w") as lk:
        fcntl.flock(lk, fcntl.LOCK_EX)
        yield


@contextlib.contextmanager
def edited(path, default=None):
    """Read-modify-write one JSON file under its lock: `with edited(p, {}) as x: x[...] = ...`. Written back only if the body ends well."""
    with locked(path):
        obj = read_json(path, default) or default
        yield obj
        write_json(path, obj)


def append(path, row: dict) -> dict:
    """Append one row to a JSON-lines file. Rows get a running "id" where the caller left it out."""
    with locked(path):
        if "id" not in row:
            row = {"id": 1, **row}
            with contextlib.suppress(OSError), open(path, "rb") as f:
                size = f.seek(0, os.SEEK_END)
                for back in (65536, size):           # one row can be longer than the first look back
                    f.seek(max(0, size - back))
                    if got := jsonl(f.read().splitlines()):
                        row["id"] = int(got[-1].get("id", 0)) + 1
                        break
        with open(path, "a") as f:
            f.write(json.dumps(row, sort_keys=True) + "\n")
    return row


def jsonl(lines) -> list[dict]:
    out = []
    for line in lines:
        with contextlib.suppress(ValueError):      # a torn last line: the writer finishes it
            out.append(json.loads(line))
    return out


def rows(path) -> list[dict]:
    with contextlib.suppress(OSError), open(path) as f:
        return jsonl(f)
    return []


def projects() -> dict:
    return read_json(home() / "projects.json", {}) or {}


def local() -> list[str]:
    """Projects that live on this machine."""
    return [n for n in projects() if (pdir(n) / "project.json").exists()]


def lib() -> Path:
    """The lib folder named to agents and their tools: lib/current while it is this one, as it outlives the next install."""
    return cur if (cur := home() / "lib" / "current").resolve() == LIB else LIB


def tool_path(ours: bool = True) -> str:
    """PATH for turns and checks: our shims first, no other install's bin (it may be deleted, or its shim call ours without end)."""
    return os.pathsep.join([str(lib() / "bin")] * ours + [d for d in os.environ.get("PATH", "").split(os.pathsep) if d and not d.startswith(str(home() / "lib") + os.sep)])


LIMITS, COORD = {"tasks": 2048, "memory": "8%"}, {"tasks": 4096, "memory": "40%", "slice": "coord"}   # a turn and all it starts: a runaway takes only itself


def scoped(argv: list, words: tuple, tasks: int, memory: str, slice: str = "") -> tuple[list, str]:
    """argv in its own scope, ended as one, pid kept: in ttp2<slice>.slice, capped, OOM-killed first. A coordinator's turn sits outside those caps and
    is the last the box's OOM killer takes (the daemon at -1000 lets it go to -950); within its own cap a runaway it started still can be."""
    unit = re.sub(r"[^A-Za-z0-9_.-]", "_", "-".join(map(str, (f"ttp2{slice}",) + words)))
    pre = ["/bin/sh", "-c", f'echo {-950 if slice == "coord" else 500} 2>/dev/null >/proc/self/oom_score_adj; exec "$0" "$@"']
    if not (shutil.which("systemd-run") and os.path.exists(f"/run/user/{os.getuid()}/bus")):
        return pre + argv, unit
    return ["systemd-run", "--user", "--scope", "-q", "--collect", f"--unit={unit}", f"--slice={unit.split('-')[0]}.slice", "-p", f"TasksMax={tasks}",
            "-p", f"MemoryMax={memory}", "--"] + pre + argv, unit


def scope_dir(unit: str) -> Path:
    return Path(f"/sys/fs/cgroup/user.slice/user-{os.getuid()}.slice/user@{os.getuid()}.service/{unit.split('-')[0]}.slice/{unit}.scope")


def scope_end(unit: str | None) -> list[str]:
    """End all of a scope at once. Returns the names of the processes it still held."""
    names = []
    with contextlib.suppress(OSError):
        for pid in (d := scope_dir(unit or "-")).joinpath("cgroup.procs").read_text().split():
            with contextlib.suppress(OSError):
                if (c := Path(f"/proc/{pid}/cmdline").read_bytes()).startswith(b"ssh: ") and b"[mux]" in c:   # a shared ssh master:
                    Path(f"/sys/fs/cgroup{Path('/proc/self/cgroup').read_text().split(':', 2)[2].strip()}/cgroup.procs").write_text(pid)
                    continue                       # others' commands go through it: it moves to the daemon's own group
                names.append(Path(f"/proc/{pid}/comm").read_text().strip())
        (d / "cgroup.kill").write_text("1")
        subprocess.run(["systemctl", "--user", "stop", "--no-block", d.name], capture_output=True)   # systemd 249 can miss it emptied
    return names


def pdir(name: str) -> Path:
    return home() / "projects" / name


def project(name: str) -> dict:
    if (cfg := read_json(pdir(name) / "project.json")) is None:
        raise SystemExit(f"ttp2: no project named {name!r} on {host()} (ttp2 ls)")
    return cfg


def agent_path(name: str, who: str) -> Path:
    return pdir(name) / "agents" / f"{who}.json"


def agents(name: str) -> dict:
    return {a["name"]: a for p in sorted((pdir(name) / "agents").glob("*.json")) if (a := read_json(p))}


@contextlib.contextmanager
def agent(name: str, who: str):
    """Read-modify-write one agent's state: `with agent(p, who) as a: a[...] = ...`."""
    with edited(agent_path(name, who)) as a:
        if a is None:
            raise SystemExit(f"ttp2: {name} has no agent {who!r} (ttp2 stream ls)")
        yield a


JOB = json.loads(os.environ.get("TTP2_JOB") or "{}")   # the jobs of the turn this process is part of: "*" all of them, "" what its words carry on, <sender> those of that one's messages


@contextlib.contextmanager
def on(ids: list | None):
    """The daemon or the user's side goes on with a turn, a wait or an ask: what is sent carries on its jobs."""
    global JOB
    old, JOB = JOB, {"*": ids, "": ids[-1:]} if ids else {}
    try:
        yield
    finally:
        JOB = old


def woke_by(msgs: list) -> list:
    """The jobs of a turn, the newest last: what the turn sends, asks or waits for goes on with that one alone, or old jobs would never end."""
    return sorted({j for m in msgs if not m.get("quiet") for j in m.get("job") or []}, key=lambda j: int(j.split("-")[0]))


job = lambda: JOB.get("*", [])[-1:]  # noqa: E731


def side(ids: list | None) -> str:
    """"tt": hosted models go first in this turn; "opus": they stay out of it; "": no lot was drawn. Woken by several jobs, the newest counts."""
    return ids[-1].rpartition("-")[2] if ids else ""


def mark(name: str, who: str, sender: str | None, wake: bool = True) -> dict:
    """The jobs a message belongs to (#176). It carries on those of the turn that sends it: of a coordinator, those the receiver's own message brought up.
    All else that wakes someone starts a job: the user, chat, GitHub, a clock, a coordinator's order. One lot per job, in pairs within project and kind: "tt"
    or "opus". An order takes over the lot of the job it came from, else the two sides would mix."""
    if ids := JOB.get(who if name == os.environ.get("TTP2_PROJECT") else f"{name}/{who}") or JOB.get(""):
        return {"job": ids}
    if not wake:
        return {}
    a, had, up = read_json(agent_path(name, who)) or {}, rows(home() / "jobs.jsonl"), JOB.get("*")
    kind = ("coordinator/" if who == "coordinator" else "stream/") + (sender if sender in ("user", "chat", "github") else "clock" if sender in (None, "ttp2") else "order" if sender == "coordinator" else "agent")
    pair = [r["side"] for r in had if (r["project"], r["kind"], r.get("root")) == (name, kind, None)]
    lot = side(up) or (random.choice(("tt", "opus")) if len(pair) % 2 == 0 else "opus" if pair[-1] == "tt" else "tt")
    root = {"root": next((r.get("root") or r["id"] for r in had if up[-1] == f"{r['id']}-{r['side']}"), None)} if up else {}
    route = who != "coordinator" and a.get("engine") == "claude" and "opus" in (a.get("model") or "opus") and (read_json(pdir(name) / "project.json") or {}).get("hosted", True)
    return {"job": [f"{append(home() / 'jobs.jsonl', {'ts': now(), 'project': name, 'who': who, 'kind': kind, 'side': lot, 'route': route} | root)['id']}-{lot}"]}


def event(name: str, kind: str, text: str, **extra) -> dict:
    """Something the coordinator must see. `wake=False` holds it for the next turn; a user's message wakes it at once."""
    job = mark(name, "coordinator", "user" if kind == "user" else extra.get("sender"), extra.get("wake", kind != "note")) if extra.get("to", "coordinator") == "coordinator" else {}
    return append(pdir(name) / "events.jsonl", {"ts": now(), "kind": kind, "text": text, **job, **extra})


def chat(name: str, sender: str, kind: str, text: str, **extra) -> dict:
    """One line of the project's chat. sender is "user", "chat" (the chat side's own words) or the agent's name."""
    return append(pdir(name) / "chat.jsonl", {"ts": now(), "from": sender, "kind": kind, "text": text, **extra})


def clock(ts: float | None = None, fmt: str = "%m-%d %H:%M") -> str:
    """A time for people: in the user's time zone (`tz` in budget.json), not the machine's."""
    zone = None
    with contextlib.suppress(Exception):
        zone = zoneinfo.ZoneInfo((read_json(home() / "budget.json", {}) or {}).get("tz") or "America/Los_Angeles")
    return datetime.datetime.fromtimestamp(now() if ts is None else ts, zone).strftime(fmt)


def usd(x: float) -> str:
    return f"${x:.2f}" if 0 < abs(x) < 10 else f"${x:.0f}"


def fmt_age(seconds: float) -> str:
    seconds = max(0, int(seconds))
    return (f"{seconds}s" if seconds < 90 else f"{seconds // 60}m" if seconds < 5400 else f"{seconds / 3600:.1f}h" if seconds < 172800 else f"{seconds // 86400}d")
