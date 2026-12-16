# SPDX-FileCopyrightText: © 2026 Tenstorrent USA, Inc.
# SPDX-License-Identifier: Apache-2.0
"""The web app link `ttp new` and `ttp connect` end with, checked before it is given.

The check asks the web app's state endpoint through the exact link (its port and token) and needs
HTTP 200 naming this project. A tunnel or daemon that is still coming up gets a few retries with
backoff. A link that does not answer is repaired once: for a remote project the kept tunnel is
restarted, then the daemon there; for a local one the daemon (which serves the web app) is
restarted if a service keeps it. A link that still fails is never printed: the line says what is
broken instead, and the command exits UNVERIFIED.
"""
from __future__ import annotations

import ipaddress
import json
import os
import re
import subprocess
import time
import urllib.error
import urllib.request
from urllib.parse import urlsplit

from . import sshcmd


LINK = re.compile(r"http://127\.0\.0\.1:(\d+)/#token=([0-9a-f]+)")
UNVERIFIED = 3            # exit code: the command did its work, but the web app link failed the check
WAITS = (0.5, 1, 2, 4, 8)  # seconds between tries while a new tunnel or daemon comes up (~15 s in all)


def _sleep(s: float) -> None:   # tests replace it
    time.sleep(s)


def check(url: str, name: str, timeout: float = 5) -> tuple[str, str]:
    """("", "") when the link answers 200 for project `name`, else (kind, what is wrong). kind is
    "down" (nothing answers), "token", "web" (an answer that is not this web app's) or "name"."""
    m = LINK.search(url or "")
    if not m:
        return "web", "there is no web address to check"
    port, tok = m.group(1), m.group(2)
    req = urllib.request.Request(f"http://127.0.0.1:{port}/api/state", headers={"X-TTP-Token": tok})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            body = json.loads(r.read() or b"null")
    except urllib.error.HTTPError as e:
        if e.code == 401:
            return "token", f"the web app on localhost:{port} refuses the link's token (HTTP 401)"
        return "web", f"localhost:{port} answers HTTP {e.code}, not the web app's state"
    except (urllib.error.URLError, OSError) as e:
        why = getattr(e, "reason", None) or e
        return "down", f"nothing answers on localhost:{port} ({why})"
    except ValueError:
        return "web", f"localhost:{port} answers, but not with the web app's state"
    got = ((body or {}).get("project") or {}).get("name") if isinstance(body, dict) else None
    if got != name:
        return "name", f"localhost:{port} serves project {got!r}, not {name!r}"
    return "", ""


def verify(url: str, name: str, waits=WAITS) -> tuple[str, str]:
    """check() with retries while nothing answers yet; other failures do not change by waiting."""
    kind, why = check(url, name)
    for w in waits:
        if kind != "down":
            break
        _sleep(w)
        kind, why = check(url, name)
    return kind, why


# --- the base a viewer reaches this project's web app at (message links) ---------------------------
BASE = re.compile(r"^http://127\.0\.0\.1:(\d+)/$")   # a local forward only: never another address
_ANSWERED: dict[str, str] = {}   # page base -> the project name it answered as, this process only


def local_base(url: str) -> str | None:
    """`url` when it names a local page base, else None: a base a viewer sends along is only
    ever its own local forward, never another address."""
    return url if BASE.match(url or "") else None


def page_answers(base: str, name: str, timeout: float = 5) -> bool:
    """True when `base` answers as this project's web app: its token-free /api/name names this
    project, so a link built on that base opens this project's pages and never whatever else
    listens on that port."""
    if not BASE.match(base or ""):
        return False
    try:
        with urllib.request.urlopen(f"{base}api/name", timeout=timeout) as r:
            got = json.loads(r.read() or b"null")
    except (urllib.error.URLError, OSError, ValueError):
        return False
    return isinstance(got, dict) and got.get("project") == name


def checked_base(base: str | None, name: str) -> str | None:
    """`base` when it answers as this project's web app, else None. A base that answers is kept
    for this process (a listener prints line after line); one that does not is retried next time."""
    if base and _ANSWERED.get(base) == name:
        return base
    if not page_answers(base or "", name):
        _ANSWERED.pop(base or "", None)
        return None
    _ANSWERED[base] = name
    return base


def public_url(url: str) -> bool:
    """Whether a reader on another machine can open `url`: its host is a name other than localhost, or a
    globally routed address (no loopback, private, link-local or shared range). Decided from the text alone,
    with no probe, so a message gets the same answer after a restart: a Slack post links only such pages
    (slacklink). A URL that does not parse opens nowhere."""
    from .netwait import loopback
    try:
        host = urlsplit(url).hostname or ""
    except ValueError:   # an unclosed bracket, or a bracketed host that is no address
        return False
    try:
        return ipaddress.ip_address(host).is_global
    except ValueError:
        return bool(host) and not loopback(host)


def tunnel_base(name: str) -> str | None:
    """The address this machine reaches that project's web app at: its kept tunnel's local port,
    checked to answer as that project. None with no kept tunnel, or when the check fails."""
    from . import tunnel
    t = tunnel.installed(name) or {} if name else {}
    return checked_base(f"http://127.0.0.1:{t['local']}/", name) if t.get("local") else None


def masked(url: str, note: str) -> str:
    """The link with its access token cut to the first 4 characters, then note (where the full one is)."""
    base, _, tok = url.partition("#token=")
    return f"{base} (token {tok[:4]}…; {note})"


def shown(url: str) -> str:
    """The link as printed: in full for the user's own shell; in a worker run (TTP_RUN_DIR set) masked,
    since its output stays in the worker's transcript and logs."""
    if not os.environ.get("TTP_RUN_DIR"):
        return url
    return masked(url, "the full link is shown only outside worker runs")


def ok_line(url: str) -> str:
    return f"web app: {shown(url)}"


def bad_line(what: str, why: str, tried: list[str]) -> str:
    done = f" Tried: {'; '.join(tried)}." if tried else ""
    return f"web app: NOT AVAILABLE ({what}): {why}.{done} No link is given until it answers."


def local(p, url: str | None, repair: bool = True) -> tuple[str, int]:
    """(line, exit code) for a project on this machine. The daemon serves the web app: when nothing
    answers and a service keeps the daemon, restart it and check again. A daemon with no service
    (`ttp stop`, --no-service) is left stopped: starting it would start spending. A worker run
    (a run that is not the coordinator's) only reports: restarting the shared daemon is the
    coordinator's or the user's. That includes a worker's `ttp new`, which leaves the new project's
    daemon down until its owner starts it."""
    from . import service
    from .coordtools import coordinator_run
    from .project import in_run
    kind, why = verify(url, p.name) if url else ("down", "the daemon has not opened its web app")
    tried: list[str] = []
    worker = in_run() and not coordinator_run()
    if kind == "down" and repair and not worker and service.installed(p):
        tried.append(f"restarted the daemon ({service.restart_service(p)})")
        url = link(p) or url   # a daemon with no port set picks a new one
        kind, why = verify(url, p.name) if url else ("down", "the daemon has not opened its web app")
    if not kind:
        return ok_line(url), 0
    if kind == "down":
        what = "daemon"
        if worker:
            why += "; the coordinator or the user restarts it"
        elif not service.installed(p):
            why += "; no service keeps the daemon running, so it stays stopped"
    else:
        what = kind
    return bad_line(what, why, tried), UNVERIFIED


def page(p, db=None) -> str | None:
    """The web app's address without its token: what message links point at (the browser holds the
    token). `db`: the caller's own connection, for threads the daemon's p.db does not belong to."""
    port = ((db or p.db).kv("web") or {}).get("port") or p.config().get("web", {}).get("port")
    return f"http://127.0.0.1:{port}/" if port else None


def link(p, db=None) -> str | None:
    """The web app's address with its access token, for `ttp web` alone."""
    from .web import token
    base = page(p, db)
    return f"{base}#token={token(p)}" if base else None


def _ssh_ok(host: str) -> str:
    """"" when this machine logs in to host without a prompt, else ssh's complaint."""
    try:
        r = subprocess.run(["ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=20", "--", host, "true"],
                           capture_output=True, text=True, timeout=60)
    except (OSError, subprocess.SubprocessError) as e:
        return str(e)
    from . import sshfail
    return "" if r.returncode == 0 else sshfail.why(r.stderr, host, r.returncode)


def remote(name: str, entry: dict, remote_port: int, tok: str) -> tuple[str, int]:
    """(line, exit code) for a project on another machine: open the kept local forward exactly as
    `ttp web <name> --tunnel --keep` does (the user's one yes to local view tunnels, consent.gate),
    check the link through it, and repair: restart the kept tunnel, then the daemon there."""
    from . import consent, tunnel
    from .web import free_port
    try:
        host = sshcmd.host(entry)
    except sshcmd.BadHost as e:
        return f"web app: not opened: {e}", UNVERIFIED
    if not tunnel.installed(name) and (why := consent.gate("tunnel", f"ttp web {name} --tunnel --keep")):
        return f"web app: not opened: a local view tunnel to {host} is {why}", UNVERIFIED
    local_port, did = tunnel.keep(name, host, remote_port, free_port)
    url = f"http://127.0.0.1:{local_port}/#token={tok}"
    kind, why = verify(url, name)
    tried: list[str] = []
    if kind == "down":
        again = tunnel.restart(name)
        tried.append(f"restarted the kept tunnel ({again})")
        kind, why = verify(url, name)
        if kind == "down" and "refused" in did + again:   # the service manager would not run it
            return bad_line("tunnel", f"{why}; the kept tunnel did not start ({did})", tried), UNVERIFIED
    if kind == "down":
        cant = _ssh_ok(host)
        if cant:
            return bad_line("tunnel", f"{why}; ssh to {host} fails without a prompt ({cant})", tried), UNVERIFIED
        try:
            r = subprocess.run(["ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=20", "--", host,
                                sshcmd.remote_cmd(entry, ["restart", name])], capture_output=True, text=True, timeout=300)
            said = (r.stdout or r.stderr).strip()[-160:] or f"exit {r.returncode}"
        except (OSError, subprocess.SubprocessError) as e:
            said = str(e)[:160]
        tried.append(f"restarted the daemon on {host} ({said})")
        kind, why = verify(url, name)
        if kind == "down":
            return bad_line("daemon", f"{why}; ssh to {host} works, so its daemon or web app is down", tried), UNVERIFIED
    if kind:
        return bad_line(kind, why, tried), UNVERIFIED
    return (f"{did}: localhost:{local_port} → {host}:{remote_port}, restarted after reboots (at login) and "
            f"network drops; `ttp web {name} --unkeep` removes it\n" + ok_line(url)), 0
