# SPDX-FileCopyrightText: © 2026 Tenstorrent USA, Inc.
# SPDX-License-Identifier: Apache-2.0
"""Each machine's reach record: did its last ssh probe answer, and when. Model-free, host-wide.

A coordinator once repeated an untested note that workers could not reach some boxes; every box answered
when probed. Now the daemon probes each listed machine (machines.load, retired ones aside) with a harmless
`ssh <alias> true` (netwait.answers) at most every ssh.reach_probe_s, in a thread (Daemon.check_reach), and
records each answer it gets elsewhere too (Daemon._check_hosts). The record (STATE under the tt-project
home) is shared by every project here, newest answer wins. The digest shows it next to the Machines list
(digest_lines, absolute times only, so it changes only when an answer does), and claimcheck marks a reply
or notify saying a machine cannot be reached false when that machine answered within ssh.reach_fresh_min
minutes, and unverified when no probe that fresh exists (judge). A locked ssh agent here (netwait.AGENT)
says nothing about the host and is never recorded. Each record also keeps the probe's exit code, seconds
and the redacted end of its stderr (ERR_CHARS), which a failed probe's digest line shows. A probe that failed
only on name lookup (LOOKUP_FAILED in its stderr) never tested the machine: its digest line says so, and judge
leaves a claim resting on it unverified."""
from __future__ import annotations

import fcntl
import json
import os
import re
import shlex
import subprocess
import time
from concurrent.futures import ThreadPoolExecutor

from . import machine_ledger as ml, machines, netwait, project, redact, schedrun, sshmux, timefmt

STATE = "machine-reach.json"
LOCK = "machine-reach.lock"
PROBE_S = 1200.0   # ssh.reach_probe_s default: a machine is probed at most this often
ERR_CHARS = 300   # the end of a probe's stderr a reach record keeps
FRESH_MIN = 30     # ssh.reach_fresh_min default: a probe this recent backs or refutes a reach claim
LOOKUP_FAILED = "could not resolve hostname"   # ssh's stderr when the name did not resolve: the host was not tried


def read() -> dict[str, dict]:
    """{alias: {"ok": bool, "ts": epoch}}; {} when nothing was probed yet."""
    try:
        data = json.loads((project.HOME_DIR / STATE).read_text())
    except (OSError, ValueError):
        return {}
    return {k: v for k, v in data.items() if isinstance(v, dict) and isinstance(v.get("ts"), (int, float))} \
        if isinstance(data, dict) else {}


def record(results: dict, now: float | None = None, details: dict | None = None) -> None:
    """Keep each listed machine's answer from `results` ({alias: netwait.answers()}), newest wins, with its
    `details` (netwait.reach's: exit code, seconds, stderr)."""
    now = time.time() if now is None else now
    known = machines.load()
    got = {a: r is True for a, r in (results or {}).items() if a in known and r is not netwait.AGENT}
    if not got:
        return
    project.HOME_DIR.mkdir(parents=True, exist_ok=True)
    fd = os.open(project.HOME_DIR / LOCK, os.O_RDWR | os.O_CREAT, 0o600)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        st = read()
        for a, ok in got.items():
            if now >= float(st.get(a, {}).get("ts") or 0):
                st[a] = {"ok": ok, "ts": now} | _detail_of((details or {}).get(a))
        project.write_json(project.HOME_DIR / STATE, {a: v for a, v in st.items() if a in known}, 0o600)
    finally:
        os.close(fd)


def _detail_of(d: dict | None) -> dict:
    """A probe's exit code, seconds and stderr end, redacted, for its reach record, and `lookup` when it failed on
    name lookup."""
    if not d:
        return {}
    err = " ".join(redact.scrub(str(d.get("err") or "")).split())[-ERR_CHARS:]
    return {"rc": d.get("rc"), "s": round(float(d.get("s") or 0), 1)} | ({"err": err} if err else {}) | \
        ({"lookup": True} if d.get("rc") and LOOKUP_FAILED in str(d.get("err") or "").lower() else {})


def _live() -> dict[str, dict]:
    return {a: m for a, m in machines.load().items() if not machines.retired(m)}


def due(now: float, every_s: float = PROBE_S) -> list[str]:
    """The listed machines whose last probe is older than `every_s` (or that were never probed), less those held
    or out whole (machine_ledger.no_ssh) or backing off after a refused connection start (sshmux.backoff_until):
    no ssh at all goes to them."""
    st = read()
    stale = [a for a in _live() if now - float(st.get(a, {}).get("ts") or 0) >= every_s]
    held = ml.no_ssh(stale, now) if stale else {}
    return [a for a in stale if a not in held and not sshmux.backoff_until(a, now)]


def cmds(p) -> dict[str, str]:
    """ssh.reach_cmd: {alias: shell command} run in place of the ssh probe, from the project root."""
    got = ((p.config().get("ssh") or {}).get("reach_cmd") if p else None) or {}
    return {str(a): f"cd {shlex.quote(str(p.root))} && {c}" for a, c in got.items() if str(c).strip()} \
        if isinstance(got, dict) else {}


def _run(cmd: str, env: dict | None, detail: dict) -> bool:
    t0 = time.monotonic()
    try:
        r = subprocess.run(cmd, shell=True, env=env, stdin=subprocess.DEVNULL, capture_output=True,
                           timeout=netwait.CONFIRM_TIMEOUT_S + 20)
    except (OSError, subprocess.SubprocessError) as e:
        detail.update(rc=None, s=time.monotonic() - t0, err=f"{type(e).__name__}: {e}")
        return False
    detail.update(rc=r.returncode, s=time.monotonic() - t0, err=(r.stderr or b"").decode(errors="replace"))
    return r.returncode == 0


def probe(aliases: list[str], env: dict | None = None, via: dict[str, str] | None = None,
          now: float | None = None) -> dict:
    """Probe each alias, record and return the answers: `via[alias]` (ssh.reach_cmd) in place of ssh when set."""
    via, details = via or {}, {}
    mine = [a for a in dict.fromkeys(aliases) if a in via]
    with ThreadPoolExecutor(max(1, len(mine))) as ex:   # all at once, beside the ssh pass: one timeout, not one each
        runs = {a: ex.submit(_run, via[a], env, details.setdefault(a, {})) for a in mine}
        got = netwait.reach([a for a in aliases if a not in via], env, details)
        got.update({a: f.result() for a, f in runs.items()})
    record(got, now, details)
    return got


def _settings(p) -> tuple[float, float]:
    ssh = (p.config().get("ssh") or {}) if p else {}
    try:
        return float(ssh.get("reach_probe_s", PROBE_S)), float(ssh.get("reach_fresh_min", FRESH_MIN)) * 60
    except (TypeError, ValueError):
        return PROBE_S, FRESH_MIN * 60.0


def probe_every(p) -> float:
    return _settings(p)[0]


def digest_lines(p, now: float | None = None) -> list[str]:
    """One line per listed machine: its last ssh probe's answer and time (home zone), never probed, held,
    not probed (machine_ledger.no_ssh), or backing off after a refused connection start (not down)."""
    now = time.time() if now is None else now
    st, live = read(), sorted(_live())[:machines.DIGEST_MACHINES]
    held = ml.no_ssh(live, now) if live else {}
    out = []
    for a in live:
        r = st.get(a)
        until = sshmux.backoff_until(a, now)
        out.append(f"- {a}: held, not probed ({held[a]})" if a in held else
                   f"- {a}: backing off until {timefmt.short(until, p, now)} (connection starts refused), not probed"
                   if until else f"- {a}: never probed" if not r else
                   f"- {a}: {'answered ssh' if r.get('ok') else _NOT_TESTED if _lookup(r) else 'no answer to ssh'} "
                   f"at {timefmt.short(float(r['ts']), p, now)}"
                   + ("" if r.get("ok") or "s" not in r else f" ({_why(r)})"))
    return out


_NOT_TESTED = "not tested by ssh name (name lookup failed)"


def _lookup(r: dict) -> bool:
    """Whether a reach record's failed probe failed only on name lookup: the machine itself was not tried."""
    return not r.get("ok") and bool(r.get("lookup"))


def _why(r: dict) -> str:
    """A failed probe's exit code, seconds and stderr end, as its digest line shows them."""
    rc = "no exit (stopped)" if r.get("rc") is None else f"exit {r['rc']}"
    err = str(r.get("err") or "")
    wait = schedrun.route_wait(err)
    if wait and wait[1] == "no_banner":
        err = schedrun.ROUTE_NO_BANNER_WHY
    return f"{rc} after {r['s']}s" + (f": {err}" if err else "")


# 'From X, ... cannot reach Y' or '... unreachable from X': reach seen from X, not from this host.
_SOURCE = re.compile(r"(?i)\bfrom\s+(?:the\s+)?([\w.-]*\w)")
_HERE = {"here", "this", "localhost"}
# 'A cannot reach B' or 'A has no route to B': A is the source, B the target; 'B cannot be reached' has no source.
_ACTIVE = re.compile(r"(?i)\b(?:(?:can(?:no|['’])t|could(?: not|n['’]t)|unable to) reach|ha(?:s|ve|d) no route to)\b")


def _source(sentence: str) -> str | None:
    """The host a reach claim is seen from, when it names one other than this host."""
    for m in _SOURCE.finditer(sentence):
        if m.group(1).lower() not in _HERE | machines.local_names():
            return m.group(1)
    return None


def _listed_machines_in(text: str) -> list[tuple[str, dict]]:
    """The listed machines `text` names, by alias or hostname."""
    return [(a, m) for a, m in machines.load().items()
            if any(n and re.search(rf"(?<![\w.-]){re.escape(n)}(?![\w-])", text, re.I)
                   for n in (a, str(m.get("hostname") or "")))]


def judge(p, sentence: str, now: float) -> tuple[str, str]:
    """('false' | 'ok' | 'unverified', why) for a sentence saying machines cannot be reached: false when one
    it names answered ssh within ssh.reach_fresh_min, ok when each it names failed one that fresh. A claim
    seen from another host ('From X, ...') is unverified: the record holds probes from this host only, and
    X itself is the claim's source, never a target (upstream note eebc378fb8d5a9c6). 'A cannot reach B' or
    'A has no route to B' is judged by B alone: A is another host (unverified) or this one, whose own answer
    says nothing of B; so is 'B is unreachable from A' or 'no route from A to B'. A probe that failed on name
    lookup (_lookup) tested nothing: unverified."""
    src = _source(sentence)
    act = _ACTIVE.search(sentence)
    if not src and act:
        me = machines.local_names()
        src = next((a for a, m in _listed_machines_in(sentence[:act.start()])
                    if a.lower() not in me and str(m.get("hostname") or "").lower() not in me), None)
    if src:
        return "unverified", f"reach from {src} is not probed here; the record holds this host's ssh probes only"
    fresh = _settings(p)[1]
    st = read()
    names = [a for a, _ in _listed_machines_in(_SOURCE.sub(" ", sentence[act.end():] if act else sentence))]
    seen = {a: st[a] for a in names if a in st and now - float(st[a]["ts"]) <= fresh}
    up = [a for a, r in seen.items() if r.get("ok")]
    if up:
        return "false", "; ".join(f"{a} answered ssh at {timefmt.short(float(seen[a]['ts']), p, now)}" for a in up)
    unnamed = [a for a, r in seen.items() if _lookup(r)]
    if unnamed:
        return "unverified", f"name lookup failed for {', '.join(unnamed)}, so its ssh probe did not test it"
    if names and len(seen) == len(names):
        return "ok", "its last ssh probe got no answer"
    return "unverified", f"no ssh probe in the last {int(fresh // 60)} min"
