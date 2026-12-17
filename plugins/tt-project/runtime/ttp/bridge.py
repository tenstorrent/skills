# SPDX-FileCopyrightText: © 2026 Tenstorrent USA, Inc.
# SPDX-License-Identifier: Apache-2.0
"""An ssh access bridge (`ttp bridge`): lab boxes reach hosts through this computer's ssh agents,
with no workstation key or credential ever stored on a box (offline certificate mode, when on, adds
the box's own key, made on the box by `--make-key`, and a short-lived certificate for it).

This computer (the user's workstation) keeps one ssh session per box and agent as a user service
(launchd agent on macOS, systemd user unit on Linux; restarted on every drop, after sleep and at
login, each restart after a random 0-60 s wait so a wake does not log them all in at once). Each session forwards exactly one of this computer's agents and links the box's end of it
to a stable path, `<socket_dir>/<agent>.sock` (default `~/.ssh/tt-agent`), and stays up only while
that agent socket exists. Hosts the box cannot reach by itself are reverse-forwarded from this
computer to a loopback port on the box (ssh ports only), so the hosts' own
source-address limits still see this computer. A destination that is a host name is carried by the
relay (bounded name resolution) and never a raw `-R <port>:<name>:22` that ssh resolves in its event
loop; only IP-literal and localhost destinations stay raw ssh forwards. Hosts the box reaches by itself (GitHub,
say) only get the agent; their traffic never passes through this computer.

On the box the tool writes one marked block at the top of ~/.ssh/config (the old file backed up
first, an older block replaced, everything else kept): a Host entry per host naming its loopback
port and `IdentityAgent <socket_dir>/<agent>.sock`. The block has no IdentityFile and nothing
else holds key material: the private keys stay in this computer's agents.

It fails closed. When this computer sleeps, loses the network or stops the session, the reverse
forwards close and the agent link dangles, so a login through it fails; nothing is cached on the
box. Every process of the box account can use a forwarded agent while its session is up: forward
only agents whose keys that account may use, and prefer agents with confirmation or destination
limits where the agent offers them. The link folder must be a private folder of the box account
(its own, 0700, not a symlink) or the session exits. Reverse forwards bind the box's loopback only:
other accounts on the box can open those ports, which reach the hosts' sshd and still need a key
(a box sshd with `GatewayPorts yes` would bind them on every interface: keep it off).
On this computer the interface relay listens only on unix sockets (folder 0700, sockets 0600).

Stale sessions recover by themselves. Every session runs inside the relay wrapper
(bridge_relay.py), which tags its remote command with a random id of this computer, the box, the
agent and the session. When a network change leaves the box's sshd holding an earlier session's
reverse-forward ports, the new session fails with 'remote port forwarding failed'; the wrapper then
makes one cleanup login (no forwards, no agent, a short timeout) that ends only the box account's
own sshd sessions with this computer's tag for the same box and agent that listen on 127.0.0.1 at one
of this session's ports or are named in a session record (each session's remote command writes one
under the box account's cache dir, so a session sshd made non-dumpable is still found after this
computer rebooted), logs one line per ended session, and starts the session again at once. A
second forward failure in a row exits, so the service's restart pacing applies. No sudo, no other
account, no untagged or interactive session, no box sshd change. `ttp setup` and upgrades re-install
services whose command changed, so an older workstation picks this up with no step of its own.

A dead agent behind a live-looking link recovers too. A session whose workstation agent died keeps
its forwarded socket file, so a link that only checks the file looks fine while every login through
it fails with 'Permission denied (publickey)'. The box-side loop asks the agents for their keys every
30 s: a link whose agent does not answer while this session's does is relinked to this session's;
this session's own agent failing twice in a row is logged and `ttp bridge status` shows the agent down,
but the session stays up: the reverse forwards do not need the agent and keep working. The box's daemon checks each link
the block names once a minute on its own (bridgewatch.py): a low status line at once, one normal
alert per outage past bridge.agent_alert_after_min, naming the bridge's agent and hosts; a drop
before the agent answered steadily for bridge.agent_steady_min continues the same outage.

On macOS the workstation stays awake while a session runs, on charger power only and never the
display: the relay holds `/usr/bin/caffeinate -s -w <its pid>` (see bridge_relay.py), which ends with
it. The top-level setting `"keep_awake": "off"` turns it off (default "on"); `ttp bridge status` ends
with one line saying held, off by setting or not on macOS. Other platforms spawn nothing.

The config is JSON (`~/.config/tt-project/bridge.json`, or --config); see
docs/access-bridge.example.json.
"""
from __future__ import annotations

import ipaddress
import json
import os
import plistlib
import re
import shlex
import shutil
import subprocess
import sys
import time
from pathlib import Path

from . import sshcmd
from .bridge_relay import AGENT_OK, STAMP
from .project import HOME_DIR, durable_write

CONFIG = Path.home() / ".config" / "tt-project" / "bridge.json"
SOCKET_DIR = "~/.ssh/tt-agent"
BEGIN = "# >>> tt-project access bridge (ttp bridge; managed, edits inside are replaced) >>>"
END = "# <<< tt-project access bridge <<<"
ENV_AGENT = "TTP_BRIDGE_AGENT"
NAME = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,62}$")
# Words that never belong in the box's block: a key file, key text, or a route that would carry
# traffic other than one ssh login (a SOCKS proxy, a jump through this computer).
FORBIDDEN = re.compile(r"(?im)^\s*(IdentityFile|CertificateFile|ForwardAgent|DynamicForward|"
                       r"ProxyCommand|ProxyJump|LocalForward|RemoteForward|PKCS11Provider)\b|PRIVATE KEY")


# a forwarded host is a loopback port here: an older entry for one of its names further down (a proxy,
# or IdentitiesOnly with a key file) must not take over, and the first value ssh reads wins
PROXY_NONE = "  ProxyCommand none"


class BadConfig(ValueError):
    pass


PORT_MIN = 1024   # a forwarded port binds on the box without privileges
PORT_MAX = 65535


def _cfg_name(v, what: str) -> str:
    if not isinstance(v, str) or not NAME.match(v):
        raise BadConfig(f"{what} {v!r}: use letters, digits, '.', '_' or '-' (no spaces, not starting with '-')")
    return v


def _port(v, what: str) -> int:
    if not isinstance(v, int) or isinstance(v, bool) or not PORT_MIN <= v <= PORT_MAX:
        raise BadConfig(f"{what}: a port from 1024 to 65535, not {v!r}")
    return v


def _keep_awake(v) -> bool:
    """bridge.keep_awake: "on" (default) or "off" (true and false accepted)."""
    word = {True: "on", False: "off"}.get(v, v) if isinstance(v, bool) else str(v).strip().lower()
    if word not in ("on", "off"):
        raise BadConfig(f"keep_awake {v!r}: \"on\" (default; on macOS the workstation stays awake on charger power, "
                        "never the display) or \"off\"")
    return word == "on"


HEALTH = {"misses": 3, "active_s": 60, "probe_floor_s": 6, "probe_cap_s": 30}   # `health`: the watcher's defaults


def _parse_health(v) -> dict:
    """bridge.health: {"misses": checks in a row that must fail before a session is restarted (3), "active_s": a
    session that moved bytes this recently is never cut (60), "probe_floor_s" and "probe_cap_s": the bounds of the
    box-side probe's time limit, which grows with the measured round trip (6 and 30)}. misses is at least 2."""
    if not isinstance(v, dict) or set(v) - set(HEALTH) or not all(isinstance(x, int) and not isinstance(x, bool)
                                                                   and x >= 1 for x in v.values()):
        raise BadConfig(f"health: an object of whole numbers >= 1, from {', '.join(HEALTH)}")
    if v.get("misses") == 1:
        raise BadConfig("health: misses is at least 2 (a single missed check never restarts a session)")
    out = {**HEALTH, **v}
    if out["probe_floor_s"] > out["probe_cap_s"]:
        raise BadConfig("health: probe_floor_s is at most probe_cap_s")
    return out


def _parse_box(box: str, b: dict) -> dict:
    """One checked box entry: its login, its agents' hosts, its hold check and its gh grants."""
    if not isinstance(b, dict):
        raise BadConfig(f"box {box}: an object")
    login = b.get("login") or {}
    if not isinstance(login, dict) or set(login) - {"agent", "identity"}:
        raise BadConfig(f"box {box}: login takes only 'agent' (a socket) and 'identity' (a .pub file)")
    if login.get("identity") and not str(login["identity"]).endswith(".pub"):
        raise BadConfig(f"box {box}: login.identity names the public key (.pub); the private key stays in the agent")
    agents = b.get("agents")
    if not isinstance(agents, dict) or not agents:
        raise BadConfig(f"box {box}: agents: at least one")
    ports: dict = {}
    names: dict = {}
    parsed: dict = {}
    for an, a in agents.items():
        _cfg_name(an, f"box {box}: agent")
        if not isinstance(a, dict) or not isinstance(a.get("agent"), str) or not a["agent"]:
            raise BadConfig(f"box {box} agent {an}: 'agent' is 'env' (this computer's SSH_AUTH_SOCK) or a socket path")
        fwd, direct = [], []
        for h in a.get("forward") or []:
            if not isinstance(h, dict):
                raise BadConfig(f"box {box} agent {an}: each forward entry is an object")
            hn = _cfg_name(h.get("name"), f"box {box} agent {an}: host")
            target = h.get("target") or hn
            if not isinstance(target, str) or target.startswith("-") or re.search(r"[\s:/@%=]", target):
                raise BadConfig(f"box {box} host {hn}: target {target!r} is a host name or address (its ssh port 22 is forwarded)")
            port = _port(h.get("port"), f"box {box} host {hn}: port")
            if port in ports and not (h.get("adopt") and ports[port] == target):
                raise BadConfig(f"box {box}: port {port} is used twice")
            ports[port] = target
            fwd.append({"name": hn, "aliases": [_cfg_name(x, f"host {hn}: alias") for x in h.get("aliases") or []],
                        "target": target, "port": port, "adopt": bool(h.get("adopt")),
                        "user": _cfg_name(h["user"], f"host {hn}: user") if h.get("user") else "",
                        "host_key_alias": _cfg_name(h.get("host_key_alias") or target, f"host {hn}: host_key_alias"),
                        "interface": _cfg_name(h["interface"], f"host {hn}: interface") if h.get("interface") else ""})
        for h in a.get("direct") or []:
            if not isinstance(h, dict):
                raise BadConfig(f"box {box} agent {an}: each direct entry is an object")
            direct.append({"name": _cfg_name(h.get("name"), f"box {box} agent {an}: host"),
                           "aliases": [_cfg_name(x, "alias") for x in h.get("aliases") or []],
                           "user": _cfg_name(h["user"], "user") if h.get("user") else "",
                           "target": _cfg_name(h["target"], "target") if h.get("target") else "",
                           "host_key_alias": _cfg_name(h["host_key_alias"], "host_key_alias") if h.get("host_key_alias") else ""})
        if not fwd and not direct:
            raise BadConfig(f"box {box} agent {an}: list the hosts it serves (forward or direct)")
        for h in fwd + direct:
            for n in [h["name"], *h["aliases"]]:
                if n in names:
                    raise BadConfig(f"box {box}: host name {n} appears twice")
                names[n] = an
        parsed[an] = {"agent": a["agent"], "forward": fwd, "direct": direct}
    hold = b.get("hold_check") or ""
    if hold and (not isinstance(hold, str) or not re.fullmatch(r"/[A-Za-z0-9_./-]+", hold)):
        raise BadConfig(f"box {box}: hold_check is an absolute path on the box (letters, digits, '_', '.', '-', '/')")
    if not isinstance(b.get("gh_pull", False), bool):
        raise BadConfig(f"box {box}: gh_pull is true or false (this computer runs the box's queued gh calls)")
    from . import ghqueue
    grants = b.get("gh_branch_prefixes", [])
    if not isinstance(grants, list) or not all(isinstance(x, str) and ghqueue._PREFIX.fullmatch(x)
                                               and x.rstrip("/") not in ("main", "master") for x in grants):
        raise BadConfig(f"box {box}: gh_branch_prefixes is a list of branch prefixes ending in '/' (beyond ttp/, "
                        "the box's branches this computer publishes or deletes)")
    policy = b.get("gh_policy_cmd", "")
    try:
        policy_ok = isinstance(policy, str) and (not policy or shlex.split(policy)[0].startswith("/"))
    except (ValueError, IndexError):
        policy_ok = False
    if not policy_ok:
        raise BadConfig(f"box {box}: gh_policy_cmd is a command on this computer starting with an absolute path "
                        "(one string, split like a shell line, never run by one) that gets each queued gh call "
                        "as JSON and exits 0 to allow it")
    return {"login": {"agent": login.get("agent", ""), "identity": login.get("identity", "")},
            "agents": parsed, "hold_check": hold, "gh_pull": b.get("gh_pull", False),
            "gh_branch_prefixes": grants, "gh_policy_cmd": policy}



def _parse_watch(w: dict) -> dict:
    """One checked watch entry: its label, its box, its box port and the target it forwards to."""
    host, _, to = str(w.get("target", "")).rpartition(":")
    if "interface" in w and "target" not in w:
        raise BadConfig(f"watch {w['label']}: an interface goes with the target it reaches")
    if "target" in w and not (isinstance(w["target"], str) and host and not host.startswith("-")
                              and not re.search(r"[\s:/@]", host) and to.isdigit() and 0 < int(to) <= PORT_MAX):
        raise BadConfig(f"watch {w['label']}: target {w['target']!r} is host:port (a host name or address)")
    return {"label": _cfg_name(w["label"], "watch label"), "box": _cfg_name(w["box"], "watch box"),
            "port": _port(w["port"], f"watch {w['label']} port"), "target": host,
            "to": int(to) if host else 0,
            "interface": _cfg_name(w["interface"], f"watch {w['label']} interface")
            if w.get("interface") else ""}


def parse(data: dict) -> dict:
    """The checked config: {"socket_dir", "keep_awake", "health" (see HEALTH), "boxes": {box: {"login": {...}, "agents": {agent: {...}}}}}.
    Each agent: {"agent": "env" or a socket path on this computer, "forward": [host...], "direct": [host...]}.
    A forwarded host: {"name", "aliases", "target", "port", "adopt", "user", "host_key_alias", "interface"}
    ("interface": this computer reaches the target only bound to that interface; see bridge_relay); a direct
    one: {"name", "aliases", "user", "target", "host_key_alias"}. A box's optional "hold_check": a command on
    the box, run as `<it> %n %h`, exiting 0 for a host someone holds (its refusal is a proxy set further down,
    which the block then leaves in place) and 1 for a free one; any other exit (a missing or broken check)
    counts as held, so the check can only keep a hold, never lift one). (the last two optional: the HostName to dial
    and the known-hosts name to check it by, for a host whose older config entries elsewhere name others).
    Raises BadConfig naming the first problem."""
    if not isinstance(data, dict):
        raise BadConfig("the config is a JSON object")
    sock = data.get("socket_dir", SOCKET_DIR)
    if not isinstance(sock, str) or not sock.startswith("~/") or re.search(r"[^A-Za-z0-9_./~-]", sock) or ".." in sock:
        raise BadConfig(f"socket_dir {sock!r}: a plain path under the box account's home, starting with '~/'")
    boxes = data.get("boxes")
    if not isinstance(boxes, dict) or not boxes:
        raise BadConfig("boxes: one entry per box (its ssh alias on this computer)")
    out: dict = {"socket_dir": sock.rstrip("/"), "boxes": {}, "keep_awake": _keep_awake(data.get("keep_awake", "on")),
           "health": _parse_health(data.get("health", {}))}
    for box, b in boxes.items():
        _cfg_name(box, "box")
        out["boxes"][box] = _parse_box(box, b)
    watch = data.get("watch", [])
    if not isinstance(watch, list) or not all(isinstance(w, dict) and {"label", "box", "port"} <= set(w)
                                              <= {"label", "box", "port", "target", "interface"} for w in watch):
        raise BadConfig('watch: a list of {"label": its launchd label or systemd unit, "box": the ssh alias it '
                        'forwards to, "port": the box port it forwards, optionally "target": the host:port it '
                        'forwards to and "interface": the one this computer reaches it through}: ssh forward '
                        'services made by hand')
    out["watch"] = [_parse_watch(w) for w in watch]
    if data.get("cert") is not None:
        from . import bridge_cert
        out["cert"] = bridge_cert.parse(data["cert"], out)
    return out


def load(path: Path | None = None) -> dict:
    path = Path(path or CONFIG).expanduser()
    try:
        data = json.loads(path.read_text())
    except OSError as e:
        raise BadConfig(f"no bridge config at {path} ({e.strerror}); start from docs/access-bridge.example.json")
    except ValueError as e:
        raise BadConfig(f"{path} is not JSON: {e}")
    return parse(data)


def _remote_path(path: str) -> str:
    """A '~/...' path as the box's shell reads it, quoted."""
    return '"$HOME/' + path[2:] + '"'


def link(cfg: dict, agent: str) -> str:
    return f"{cfg['socket_dir']}/{agent}.sock"


def _local_path(p: str) -> str:
    return str(Path(p).expanduser())


def _ssh_opt(key: str, value: str) -> str:
    """-o value; ssh splits on spaces, so a path with one is quoted for it."""
    return f'{key}="{value}"' if re.search(r"\s", value) else f"{key}={value}"


CHECK_S = 30     # how often the box-side loop asks the agent behind the link for its keys
AGENT_DOWN_CHECK_S = 120   # the extra wait between its checks while its own forwarded agent keeps failing


def remote_command(cfg: dict, agent: str) -> str:
    """Run on the box: link the forwarded agent to its stable path and stay up while it answers.
    Every CHECK_S it asks the agents for their keys: a link whose agent does not answer while this
    session's does is relinked here; this session's own agent failing twice in a row is logged once (with
    ssh-add's exit code) and again when it answers, and the session stays up: its forwards do not need the agent.
    Exit 3 when the box's sshd gave no agent (the login key's authorized_keys line forbids it), 4 when
    the link folder is not a private folder of the box account (its own, 0700, not a symlink).
    The folder and link are touched only when they change: a reconnect to the same path leaves them."""
    d = _remote_path(cfg["socket_dir"])
    sock = _remote_path(link(cfg, agent))
    private = f'[ -n "$(find {d} -prune -type d -user "$(id -u)" -perm 700)" ]'
    refuse = f'{{ echo "$(ts) ttp bridge: {cfg["socket_dir"]} is not a private folder of this account" >&2; exit 4; }}'
    return (f"ts() {{ date '+{STAMP}'; }}; "   # each line's head, as the relay stamps its own
            f'[ -n "$SSH_AUTH_SOCK" ] || {{ echo "$(ts) ttp bridge: no forwarded agent (the login key may not forward one)" >&2; exit 3; }}; '
            f"umask 077; [ ! -L {d} ] || {refuse}; [ -d {d} ] || mkdir -p {d}; "
            f"{private} || chmod 700 {d} 2>/dev/null; {private} || {refuse}; "
            f'[ "$(readlink {sock} 2>/dev/null)" = "$SSH_AUTH_SOCK" ] || ln -sfn "$SSH_AUTH_SOCK" {sock} || exit 4; '
            f'echo "$(ts) ttp bridge: {agent} agent linked"; {AGENT_OK}; n=0; while [ -S "$SSH_AUTH_SOCK" ]; do sleep {CHECK_S}; '
            f'if ok "$SSH_AUTH_SOCK"; then [ $n -lt 2 ] || echo "$(ts) ttp bridge: {agent} forwarded agent answers again"; n=0; '
            f'[ "$(readlink {sock} 2>/dev/null)" = "$SSH_AUTH_SOCK" ] || ok {sock} || '
            f'{{ ln -sfn "$SSH_AUTH_SOCK" {sock} && echo "$(ts) ttp bridge: {agent} agent relinked (the link\'s agent did not answer)"; }}; '
            f'else [ $n -ge 3 ] || n=$((n+1)); [ $n -ne 2 ] || echo "$(ts) ttp bridge: {agent} forwarded agent stopped answering '
            f'ssh-add exit $r, the session stays up" >&2; [ $n -lt 2 ] || sleep {AGENT_DOWN_CHECK_S}; fi; done')


def named_target(target: str) -> bool:
    """Whether the forward's destination is a host name ssh must not resolve itself: ssh resolves
    -R destinations in its event loop when a connection reaches the port, so a name that does not
    resolve here would freeze the whole session; the relay resolves within a bound instead."""
    from .netwait import loopback
    if loopback(target):
        return False
    try:
        ipaddress.ip_address(target)
        return False
    except ValueError:
        return True


def ssh_argv(cfg: dict, box: str, agent: str, ssh: str | None = None) -> list[str]:
    """The session for one box and agent: forwards that agent and the reverse forwards of its
    hosts; its own connection (never a shared ControlMaster); exits on a lost forward or link."""
    sshcmd.check_host(box)
    b = cfg["boxes"][box]
    a = b["agents"][agent]
    # The system ssh, never a wrapper earlier on this run's PATH: the service outlives the run.
    system = "/usr/bin/ssh" if os.path.exists("/usr/bin/ssh") else shutil.which("ssh") or "ssh"
    argv = [ssh or system, "-T", "-n", "-o", "BatchMode=yes", "-o", "ExitOnForwardFailure=yes",
            "-o", "ServerAliveInterval=15", "-o", "ServerAliveCountMax=3", "-o", "ConnectTimeout=20",
            "-o", "ControlMaster=no", "-o", "ControlPath=none"]
    if b["login"]["agent"]:
        argv += ["-o", _ssh_opt("IdentityAgent", _local_path(b["login"]["agent"]))]
    if b["login"]["identity"]:
        argv += ["-o", "IdentitiesOnly=yes", "-o", _ssh_opt("IdentityFile", _local_path(b["login"]["identity"]))]
    if a["agent"] == "env":
        # ssh points SSH_AUTH_SOCK at its IdentityAgent, so ForwardAgent=yes would forward the login's
        # agent; the service's own agent goes under a name of its own instead.
        argv = ["/bin/sh", "-c", f'{ENV_AGENT}="$SSH_AUTH_SOCK"; export {ENV_AGENT}; exec "$@"', "ttp-bridge",
                *argv, "-o", f"ForwardAgent=${{{ENV_AGENT}}}"]
    else:
        argv += ["-o", _ssh_opt("ForwardAgent", _local_path(a["agent"]))]
    for h in a["forward"]:
        if h["adopt"]:
            continue
        dest = (str(relay_dir(box, agent) / f"{h['name']}.sock")
                if h["interface"] or named_target(h["target"]) else f"{h['target']}:22")
        argv += ["-R", f"127.0.0.1:{h['port']}:{dest}"]
    return argv + ["--", box, remote_command(cfg, agent)]


def relay_dir(box: str, agent: str) -> Path:
    return HOME_DIR / "bridge-relay" / f"{box}.{agent}"


RELAY = HOME_DIR / "bridge_relay.py"
RELAY_MODE = 0o600   # the installed relay copy: readable by this account only


def service_argv(cfg: dict, box: str, agent: str, ssh: str | None = None, platform: str | None = None) -> list[str]:
    """What the service runs: the session inside the relay wrapper (a copy of bridge_relay.py, installed
    by setup), which tags it, recovers from a stale session holding its ports, relays the hosts
    reached through one interface and, on macOS unless `keep_awake` is off, holds the sleep assertion; each
    restart first waits the random start delay (tunnel.spread()) so a wake does not log every session in at once."""
    argv = ssh_argv(cfg, box, agent, ssh)
    bound = [h for h in cfg["boxes"][box]["agents"][agent]["forward"]
             if (h["interface"] or named_target(h["target"])) and not h["adopt"]]
    py = "/usr/bin/python3" if os.path.exists("/usr/bin/python3") else sys.executable
    awake = ["--keep-awake"] if cfg.get("keep_awake", True) and (platform or sys.platform) == "darwin" else []
    active = cfg.get("health", HEALTH)["active_s"]
    if active != HEALTH["active_s"]:   # the relay's cleanup spares a session that moved bytes this recently
        awake += ["--active-s", str(active)]
    from .tunnel import spread
    return spread([py, str(RELAY), "--tag", f"{box}/{agent}", "--link", link(cfg, agent), *awake,
                   str(relay_dir(box, agent)), *[f"{h['name']}={h['target']}%{h['interface']}"
                                                 if h["interface"] else f"{h['name']}={h['target']}" for h in bound], "--",
                   *argv], bridge_marker(box, agent))


def install_relay() -> bool:
    """Copy bridge_relay.py where the service runs it, only when its content changed; True when it did."""
    data = Path(__file__).with_name("bridge_relay.py").read_bytes()
    try:
        if RELAY.read_bytes() == data:
            return False
    except OSError:
        pass
    durable_write(RELAY, data, mode=RELAY_MODE)
    return True


def render_block(cfg: dict, box: str) -> str:
    """The box's marked ~/.ssh/config block. No IdentityFile, no proxy: an agent socket and loopback ports only.
    It ends with `Match all` so what follows in the file is not scoped to its last Host."""
    from . import bridge_cert
    offline, allowed = bridge_cert.block_lines(cfg, box)
    hold = cfg["boxes"][box].get("hold_check", "")
    lines = [BEGIN, "# Logins here use this box's link to an agent on the user's workstation; they fail while",
             "# that workstation is asleep or its session is down" + (
                 " and the certificate below has ended." if offline else ". No key is stored on this box.")]
    lines += offline
    for an, a in cfg["boxes"][box]["agents"].items():
        ident = link(cfg, an)
        for h in a["forward"]:
            lines += ["", f"Host {' '.join([h['name'], *h['aliases']])}", "  HostName 127.0.0.1", f"  Port {h['port']}",
                      f"  HostKeyAlias {h['host_key_alias']}", "  StrictHostKeyChecking accept-new",
                      f"  IdentityAgent {ident}", *([] if hold else [PROXY_NONE]), "  IdentitiesOnly no",
                      "  ServerAliveInterval 15", "  ServerAliveCountMax 3"]
            if h["user"]:
                lines.append(f"  User {h['user']}")
        for h in a["direct"]:
            lines += ["", f"Host {' '.join([h['name'], *h['aliases']])}", f"  IdentityAgent {ident}"]
            if h["target"]:
                lines.append(f"  HostName {h['target']}")
            if h["host_key_alias"]:
                lines.append(f"  HostKeyAlias {h['host_key_alias']}")
            if h["user"]:
                lines.append(f"  User {h['user']}")
    if hold:   # the proxy goes off only for a host its hold check does not hold, so a hold keeps refusing
        names = [n for a in cfg["boxes"][box]["agents"].values() for h in a["forward"] for n in [h["name"], *h["aliases"]]]
        if names:
            # only a clear "not held" (exit 1) lifts the proxy: a missing or failing check keeps the hold
            lines += ["", f"Match originalhost {','.join(names)} exec \"sh -c '{hold} %n %h; [ $? -eq 1 ]'\"", PROXY_NONE]
    block = "\n".join(lines + ["", "Match all", END]) + "\n"
    check_block(block, allowed)
    return block


def check_block(block: str, allowed: set[str] | frozenset = frozenset()) -> None:
    """Fail closed: refuse a block that would name a key file, hold key text or proxy traffic. The only
    key-file lines let through are the exact ones of the offline certificate entries (allowed), and the
    only proxy line is `ProxyCommand none`, which turns off a proxy an older entry further down sets."""
    for m in FORBIDDEN.finditer(block):
        start, end = block.rfind("\n", 0, m.start(1)) + 1, block.find("\n", m.end(1))
        line = block[start:end if end >= 0 else None]
        if m.group(1) in ("IdentityFile", "CertificateFile") and line in allowed:
            continue
        if line == PROXY_NONE:
            continue
        raise BadConfig(f"refusing the box block: it has {m.group(0).strip()!r} (no key files, keys or proxies on a box)")


def merge(old: str, block: str) -> str:
    """The box's ssh config with the block at the top: an earlier block (wherever it is) replaced,
    every other line kept as it was. Its Host entries come first so they win over older ones."""
    rest = strip(old)
    return block + ("\n" + rest if rest.strip() else "")


def strip(text: str) -> str:
    """text without the marked block."""
    out, inside = [], False
    for ln in text.splitlines(keepends=True):
        if ln.rstrip("\n") == BEGIN:
            inside = True
        elif inside and ln.rstrip("\n") == END:
            inside = False
        elif not inside:
            out.append(ln)
    return "".join(out).lstrip("\n")


# --- this computer's user services -------------------------------------------------------------

GH_PULL = "gh-pull"   # the service running a box's queued gh calls here (`ttp bridge gh-pull --loop`)


def label(box: str, agent: str) -> str:
    return f"com.tt-project.bridge.{box}.{agent}"


def service_file(box: str, agent: str, platform: str | None = None) -> Path:
    if (platform or sys.platform) == "darwin":
        return Path.home() / "Library" / "LaunchAgents" / f"{label(box, agent)}.plist"
    from . import hoststate
    return hoststate.unit_dir() / f"{label(box, agent)}.service"


def bridge_marker(box: str, agent: str) -> Path:
    return HOME_DIR / f"bridge-{box}-{agent}.start"


CRASH_WINDOW_S = 3600   # a gh pull loop that started CRASH_STARTS times within this keeps crashing
CRASH_STARTS = 5
START_RECORDS = 2 * CRASH_STARTS   # starts kept: a crash window needs CRASH_STARTS, the rest spans a roll


def _loop_starts(box: str) -> Path:
    return HOME_DIR / f"bridge-{box}-{GH_PULL}.starts"


def loop_started(box: str, now: float | None = None) -> None:
    """Record one start of `box`'s gh pull loop (its last few; loop_ok() clears them), so status() can tell a crash
    loop from a running one."""
    f = _loop_starts(box)
    try:
        kept = f.read_text().split()[-START_RECORDS:] if f.is_file() else []
        f.parent.mkdir(parents=True, exist_ok=True)
        durable_write(f, "\n".join([*kept, f"{now or time.time():.0f}"]) + "\n", sync=False)
    except OSError:
        pass   # a start record is diagnosis only: the loop runs without it


def loop_ok(box: str) -> None:
    """`box`'s gh pull loop finished a round: its earlier starts were no crash loop, or one that is over."""
    _loop_starts(box).unlink(missing_ok=True)


def crash_loop(box: str, now: float | None = None) -> int:
    """How often `box`'s gh pull loop started in the last CRASH_WINDOW_S with no round finished since, if CRASH_STARTS
    or more (else 0)."""
    now = now or time.time()
    try:
        n = sum(1 for t in _loop_starts(box).read_text().split() if t.isdigit() and now - int(t) < CRASH_WINDOW_S)
    except OSError:
        return 0
    return n if n >= CRASH_STARTS else 0


THROTTLE_S = 10   # launchd's least wait between two starts of the same service


def launchd_plist(box: str, agent: str, argv: list[str]) -> dict:
    log = str(HOME_DIR / f"bridge-{box}-{agent}.log")
    return {"Label": label(box, agent), "ProgramArguments": argv, "RunAtLoad": True, "KeepAlive": True,
            "ThrottleInterval": THROTTLE_S, "ProcessType": "Background", "StandardOutPath": log, "StandardErrorPath": log}


def systemd_unit(box: str, agent: str, argv: list[str]) -> str:
    from .tunnel import _unit_escape
    return (f"[Unit]\nDescription=tt-project: access bridge to {box} ({agent} agent)\nStartLimitIntervalSec=0\n\n"
            f"[Service]\nExecStart={_unit_escape(' '.join(shlex.quote(a) for a in argv))}\n"
            f"Restart=always\nRestartSec=5\nRestartSteps=10\nRestartMaxDelaySec=300\n\n"
            f"[Install]\nWantedBy=default.target\n")


TIMEOUT_RC = 124   # what a cut-off command reports, as the shell's timeout(1) does


def _run(argv: list[str], timeout: int = 60, inp: str | None = None) -> subprocess.CompletedProcess:
    try:
        return subprocess.run(argv, capture_output=True, text=True, timeout=timeout, input=inp)
    except subprocess.TimeoutExpired:
        return subprocess.CompletedProcess(argv, TIMEOUT_RC, "", f"timed out after {timeout}s")


def _run_box(box: str, script: str, timeout: int = 40, inp: str | None = None) -> subprocess.CompletedProcess:
    """One plain login to the box (its own connection) running script."""
    return _run(["ssh", "-T", "-o", "BatchMode=yes", "-o", "ConnectTimeout=15", "-o", "ControlMaster=no",
                 "-o", "ControlPath=none", "--", sshcmd.check_host(box), script], timeout, inp)


def start(box: str, agent: str, argv: list[str], platform: str | None = None) -> str:
    from .tunnel import skip_next_wait   # this start skips the random start delay; later restarts wait it
    platform = platform or sys.platform
    f = service_file(box, agent, platform)
    f.parent.mkdir(parents=True, exist_ok=True)
    HOME_DIR.mkdir(parents=True, exist_ok=True)
    if platform == "darwin":
        durable_write(f, plistlib.dumps(launchd_plist(box, agent, argv)))
        skip_next_wait(argv)
        from .service import _reload   # bootout, then bootstrap retried past launchd's error 5 right after it
        r = _reload(label(box, agent), f, lambda *a: _run(list(a)))
        return ("launchd agent started" if r.returncode == 0
                else f"launchd refused it: {(r.stderr or r.stdout).strip()[:200]}")
    durable_write(f, systemd_unit(box, agent, argv))
    _run(["systemctl", "--user", "daemon-reload"])
    r = _run(["systemctl", "--user", "enable", "--", f"{label(box, agent)}.service"])
    if r.returncode == 0:
        skip_next_wait(argv)
        _run(["systemctl", "--user", "restart", "--", f"{label(box, agent)}.service"])   # one start, stopped or not
    return "systemd user unit started" if r.returncode == 0 else f"systemd refused it: {r.stderr.strip()[:200]}"


def stop(box: str, agent: str, platform: str | None = None, remove: bool = False) -> str:
    """Stop the session (its forwards close and the box's link dangles); remove: also its service file."""
    platform = platform or sys.platform
    f = service_file(box, agent, platform)
    if not f.is_file():
        return "not installed"
    if platform == "darwin":
        _run(["launchctl", "bootout", f"gui/{os.getuid()}/{label(box, agent)}"])
    else:
        _run(["systemctl", "--user", "disable" if remove else "stop", "--now", "--", f"{label(box, agent)}.service"])
    if remove:
        f.unlink()
        bridge_marker(box, agent).unlink(missing_ok=True)
    return "stopped and removed" if remove else "stopped"


def running(box: str, agent: str, platform: str | None = None) -> bool:
    platform = platform or sys.platform
    if platform == "darwin":
        r = _run(["launchctl", "print", f"gui/{os.getuid()}/{label(box, agent)}"])
        return r.returncode == 0 and bool(re.search(r"^\s*state = running", r.stdout, re.M))
    return _run(["systemctl", "--user", "is-active", "--quiet", "--", f"{label(box, agent)}.service"]).returncode == 0


def write_block(cfg: dict, box: str) -> str:
    """Write the block into the box's ~/.ssh/config (backup first, merged). Returns what was done."""
    r = _run_box(box, 'cat "$HOME/.ssh/config" 2>/dev/null; true')
    if r.returncode != 0:
        raise RuntimeError(f"could not read {box}'s ssh config: {r.stderr.strip()[:200]}")
    old = r.stdout
    new = merge(old, render_block(cfg, box))
    if new == old:
        return "block already current"
    stamp = time.strftime("%Y%m%d-%H%M%S")
    w = _run_box(box, replace_config_script(stamp), inp=new)
    if w.returncode != 0:
        raise RuntimeError(f"could not write {box}'s ssh config: {w.stderr.strip()[:200]}")
    if "unchanged" in w.stdout:
        return "block already current"
    return f"block written (backup ~/.ssh/config.bak-ttp-bridge-{stamp})" if old else "block written (new config)"


def remove_block(box: str) -> str:
    r = _run_box(box, 'cat "$HOME/.ssh/config" 2>/dev/null; true')
    if BEGIN not in r.stdout:
        return "no block"
    stamp = time.strftime("%Y%m%d-%H%M%S")
    w = _run_box(box, replace_config_script(stamp), inp=strip(r.stdout))
    if w.returncode != 0:
        return f"could not remove the block: {w.stderr.strip()[:200]}"
    return "no block" if "unchanged" in w.stdout else "block removed"


def replace_config_script(stamp: str) -> str:
    """Run on the box with the new ~/.ssh/config on stdin: staged outside ~/.ssh and compared there, so
    a run that changes nothing writes nothing in ~/.ssh; else a backup, then an atomic rename."""
    return ('set -e; umask 077; c="$HOME/.ssh/config"; t=$(mktemp "${TMPDIR:-/tmp}/ttp-bridge.XXXXXX"); '
            'trap \'rm -f "$t"\' EXIT; cat > "$t"; '
            'if [ -e "$c" ] && cmp -s "$t" "$c"; then echo unchanged; exit 0; fi; '
            'mkdir -p "$HOME/.ssh"; '
            f'if [ -e "$c" ]; then cp -p "$c" "$c.bak-ttp-bridge-{stamp}"; fi; '
            'cp "$t" "$c.ttp-bridge.tmp"; chmod 600 "$c.ttp-bridge.tmp"; mv "$c.ttp-bridge.tmp" "$c"; echo written')


def _held_file() -> Path:
    return HOME_DIR / "bridge-held.json"   # {box: [services]} hold_pass stopped, started again once the hold ends


def held_boxes(boxes) -> dict[str, str]:
    """{box: why} for the boxes whose machine is held for every project or out whole (machine_ledger.no_ssh):
    no bridge goes into one while that stands. It reads the holds and outages recorded on this computer only."""
    from . import machine_ledger as ml
    return ml.no_ssh(list(boxes)) if boxes else {}


def _services(cfg: dict, box: str) -> list[str]:
    """A box's sessions: one per agent, and GH_PULL for its delivery.gh_route "workstation" calls (ghqueue)."""
    return [*cfg["boxes"][box]["agents"], *([GH_PULL] if cfg["boxes"][box].get("gh_pull") else [])]


def _start_service(cfg: dict, box: str, an: str, platform: str | None) -> str:
    if an == GH_PULL:
        from .ghqueue import service_argv as gh_argv
        return start(box, an, gh_argv(box), platform)
    argv = service_argv(cfg, box, an, platform=platform)
    if str(RELAY) in argv:
        install_relay()
    return start(box, an, argv, platform)


def setup(cfg: dict, boxes: list[str], platform: str | None = None) -> list[str]:
    """Write each box's block and start its sessions; a held box (held_boxes()) is refused, with why."""
    out, closed = [], held_boxes(boxes)
    for box in boxes:
        if box in closed:
            out.append(f"{box}: refused: {closed[box]}; no bridge into it while that stands "
                       f"(`ttp bridge setup {box}` works again once it ends)")
            continue
        out.append(f"{box}: {write_block(cfg, box)}")
        for an in _services(cfg, box):
            out.append(f"{box} {an}: {_start_service(cfg, box, an, platform)}")
    from . import bridge_watch
    out.append(f"self-heal watch: {bridge_watch.install(platform)}")
    return out


def hold_pass(cfg: dict, platform: str | None = None) -> list[str]:
    """Tear down the sessions into each box held (held_boxes()): stopped and removed, so no login starts them again,
    and remembered (_held_file); once the hold ends they start again. One line per session it stopped or started."""
    try:
        was = json.loads(_held_file().read_text())
    except (OSError, ValueError):
        was = {}
    closed, out = held_boxes(cfg["boxes"]), []
    for box in cfg["boxes"]:
        if box in closed:
            got = [an for an in _services(cfg, box) if service_file(box, an, platform).is_file()]
            for an in got:
                out.append(f"{box} {an}: {stop(box, an, platform, remove=True)} ({closed[box]})")
            if got:
                was[box] = sorted({*was.get(box, []), *got})
        elif box in was:
            left = []
            for an in was.pop(box):
                if an in _services(cfg, box):
                    said = _start_service(cfg, box, an, platform)
                    out.append(f"{box} {an}: {said} (its hold ended)")
                    left += [] if said.endswith("started") else [an]
            if left:
                was[box] = left   # tried again at the next pass
    if out:
        durable_write(_held_file(), json.dumps(was))
    return out


def installed_argv(box: str, agent: str, platform: str | None = None) -> list[str] | None:
    """The command an installed service runs, or None when it is not installed (or unreadable)."""
    f = service_file(box, agent, platform)
    try:
        if (platform or sys.platform) == "darwin":
            return list(plistlib.loads(f.read_bytes()).get("ProgramArguments") or [])
        for ln in f.read_text().splitlines():
            if ln.startswith("ExecStart="):
                from .tunnel import _unit_unescape
                return shlex.split(_unit_unescape(ln[len("ExecStart="):]))
    except (OSError, ValueError, plistlib.InvalidFileException):
        return None
    return None


def refresh(platform: str | None = None, path: Path | None = None, restarted: dict | None = None) -> list[str]:
    """After `ttp setup` or an upgrade: re-install the relay copy and restart each installed session
    whose command changed, or every one when the relay copy changed (a running session keeps the old
    relay's code until it restarts), into `restarted`: (box, agent) -> what the restart said. An installed
    self-heal watch moves onto this release's runtime, config or not. Nothing when no bridge is
    configured or installed here."""
    if os.environ.get("TTP_TEST_NO_BRIDGE_REFRESH"):
        return []
    from . import bridge_watch
    watched = bridge_watch.service_files(platform)[0].is_file()
    if not (path or CONFIG).is_file():
        return _refresh_watch(platform) if watched else []
    try:
        cfg = load(path)
    except (BadConfig, OSError, ValueError) as e:
        return [f"bridge: config not read ({e}); services left as they are"] + (
            _refresh_watch(platform) if watched else [])
    out, have = [], {(box, an): installed_argv(box, an, platform) for box, b in cfg["boxes"].items()
                     for an in b["agents"]}
    have = {k: v for k, v in have.items() if v is not None}
    relay = bool(have) and install_relay()
    for (box, an), old in have.items():
        argv = service_argv(cfg, box, an, platform=platform)
        if old != argv or relay:
            said = start(box, an, argv, platform)
            if restarted is not None:
                restarted[(box, an)] = said
            out.append(f"bridge {box} {an}: {'service command' if old != argv else 'relay'} changed; {said}")
    if have or cfg.get("watch") or watched:
        out += _refresh_watch(platform)
    return out


def _refresh_watch(platform: str | None) -> list[str]:
    from . import bridge_watch
    said = bridge_watch.install(platform)
    return [] if said == "unchanged" else [f"bridge self-heal watch: {said}"]


CHECK_WAIT_S = 30   # a restarted session needs a few seconds to log in and forward its links
STATUS_RETRY_S = 3   # the wait between two status checks while a restarted session logs in


def refresh_checked(platform: str | None = None, path: Path | None = None,
                    wait_s: float | None = None) -> tuple[list[str], int]:
    """refresh, then `ttp bridge status`'s check of each box whose session it restarted, retried while the
    sessions connect (at most wait_s). rc 1, with the links still down and launchd's answer, when any is."""
    restarted: dict = {}
    out = refresh(platform, path, restarted)
    if not restarted:
        return out, 0
    cfg = load(path)
    boxes = sorted({box for box, _ in restarted})
    deadline = time.time() + (CHECK_WAIT_S if wait_s is None else wait_s)
    while True:
        lines, rc = status(cfg, boxes, platform)
        if rc == 0 or time.time() >= deadline:
            break
        time.sleep(STATUS_RETRY_S)
    out += [f"bridge status: {ln}" for ln in lines]
    if rc:
        down = [f"{box} {an}" + (f" ({said})" if "refused" in said else "")
                for (box, an), said in sorted(restarted.items())
                if any(ln.startswith((f"{box} {an}: DOWN", f"{box}: ")) for ln in lines)]
        out.append(f"bridge: still down after its restart: {'; '.join(down) or ', '.join(boxes)}; "
                   f"`ttp bridge status` shows it, `ttp bridge setup <box>` restarts it")
    return out, rc


BANNER_READ = ("IFS= read -r -t $2 -n 255 b <&3 || exit 1; case \"$b\" in SSH-2.0-?*|SSH-1.99-?*) "
               "printf %s \"$b\";; *) exit 1;; esac")


def port_probe(port: int | str, timeout: int | str = 10) -> str:
    """On a box, classify one loopback forward by its SSH banner, not merely a TCP connection."""
    return (f"( b=$(timeout {timeout} bash -c 'exec 3<>/dev/tcp/127.0.0.1/$1 || exit 7; " + BANNER_READ +
            f"' _ {port} {timeout} 2>/dev/null); rc=$?; "
            f"if [ -n \"$b\" ]; then echo \"up {port}\"; elif [ $rc = 7 ]; then echo \"none {port}\"; "
            f"else echo \"down {port}\"; fi )")


def probe_script(cfg: dict, box: str) -> str:
    """Read-only, on the box: per agent whether its link answers and how many keys it offers; per
    forwarded host whether its port listens; the block's presence; what the socket dir holds. A link whose
    agent does not answer reads `dead`, never a hang: `ssh-add -l` is bounded (`timeout 10` where the box has it)."""
    b = cfg["boxes"][box]
    parts = [f'd={_remote_path(cfg["socket_dir"])}', 't=; command -v timeout >/dev/null 2>&1 && t="timeout 10"', AGENT_OK,
             f'grep -qxF {shlex.quote(BEGIN)} "$HOME/.ssh/config" 2>/dev/null && echo "block yes" || echo "block no"']
    for an, a in b["agents"].items():
        s = _remote_path(link(cfg, an))
        parts.append(f'if [ -S {s} ]; then if ok {s}; then echo "agent {an} up $(printf "%s\\n" "$o" | grep -c SHA256)"; '
                     f'else echo "agent {an} dead 0"; fi; else echo "agent {an} down 0"; fi')
        for h in a["forward"]:
            parts.append(f'if [ -n "$t" ]; then {port_probe(h["port"])} & fi')
    parts.append("wait")
    parts.append('for f in "$d"/* "$d"/.*; do [ -e "$f" ] || [ -L "$f" ] || continue; case "$f" in */.|*/..|*.sock.up|*.sock.up.[0-9]*) continue;; esac; '
                 'if [ -S "$f" ] || [ -L "$f" ]; then echo "file sock ${f##*/}"; else echo "file other ${f##*/}"; fi; done')
    return "bash -c " + shlex.quote("\n".join(parts))


def parse_probe(text: str) -> dict:
    out: dict = {"block": False, "agents": {}, "ports": {}, "port_state": {}, "other_files": []}
    for ln in text.splitlines():
        w = ln.split()
        if w[:1] == ["block"]:
            out["block"] = w[1:2] == ["yes"]
        elif w[:1] == ["agent"] and len(w) == 4:
            out["agents"][w[1]] = {"up": w[2] == "up", "dead": w[2] == "dead", "keys": int(w[3]) if w[3].isdigit() else 0}
        elif len(w) == 2 and w[0] in ("up", "down", "none") and w[1].isdigit():
            out["ports"][int(w[1])] = w[0] == "up"
            out["port_state"][int(w[1])] = w[0]
        elif w[:2] == ["file", "other"]:
            out["other_files"].append(" ".join(w[2:]))
    return out


def keep_awake_line(cfg: dict, boxes: list[str], platform: str | None = None) -> str:
    """The one keep-awake status line: held (charger only), off by setting, or not on macOS."""
    if (platform or sys.platform) != "darwin":
        return "keep-awake: not on macOS (nothing is held)"
    if not cfg.get("keep_awake", True):
        return "keep-awake: off by setting (bridge keep_awake: off)"
    held = any("--keep-awake" in (installed_argv(box, an, platform) or []) and running(box, an, platform)
               for box in boxes for an in cfg["boxes"][box]["agents"])
    if held:
        return "keep-awake: held (charger power only; the display may sleep)"
    return ("keep-awake: on, held while a session runs (charger power only; the display may sleep); "
            "not held now (`ttp bridge setup` installs the session)")


def _agent_status(box: str, an: str, a: dict, p: dict, platform: str | None, deep: bool) -> tuple[bool, list[str]]:
    """One session's status line, and with deep what each problem on it means; whether it is ok."""
    from . import bridge_watch
    svc = "running" if running(box, an, platform) else ("stopped" if service_file(box, an, platform).is_file()
                                                        else "not installed")
    ag = p["agents"].get(an, {"up": False, "dead": False, "keys": 0})
    ports = []
    for h in a["forward"]:
        probe = p["port_state"].get(h["port"], "unknown")
        if probe == "up":
            state = "SSH banner ok"
        elif probe == "unknown":
            state = "SSH banner unknown (box probe did not report)"
        elif probe == "none":
            state = "no SSH banner (tunnel down)"
        else:
            far = bridge_watch.dest_state(h) if bridge_watch.dest_resolves(h) else "unreachable"
            why = {"up": "tunnel down", "no banner": "far side unreachable from the bridge",
                   "unreachable": "far side unreachable from the bridge"}.get(far, "far-side probe timed out")
            state = f"no SSH banner ({why})"
        ports.append(f"{h['name']}:{h['port']} {state}")
    ok = svc == "running" and ag["up"] and ag["keys"] > 0 and all(p["ports"].get(h["port"]) for h in a["forward"])
    out = [(f"{box} {an}: {'OK' if ok else 'DOWN'} (session {svc}; agent link "
            f"{'up, ' + str(ag['keys']) + ' key(s)' if ag['up'] else 'down: not answering' if ag['dead'] else 'down'}"
            + (f"; {', '.join(ports)}" if ports else "")
            + (f"; direct: {', '.join(h['name'] for h in a['direct'])}" if a["direct"] else "") + ")")]
    if deep and not ok:
        log = HOME_DIR / f"bridge-{box}-{an}.log"
        tail = log.read_text(errors="replace").strip().splitlines()[-3:] if log.is_file() else []
        held = [f"{h['name']}:{h['port']}" for h in a["forward"] if p["ports"].get(h["port"]) and not ag["up"] and not ag["dead"]]
        if held:
            out.append(f"  port {', '.join(held)} listens on the box while this session's link is down: an "
                       "earlier (stale) session holds it; the session ends it and retries on its next start")
        if svc != "running":
            out.append(f"  the session is not running: `ttp bridge setup {box}` starts it")
        elif ag["dead"]:
            out.append("  the session and its forwards stay up while the agent on this computer does not answer; "
                       "the link works again once the agent does")
        elif not ag["up"]:
            out.append("  the session runs but the box has no live link yet; if the log says 'no forwarded "
                       "agent', the login key's authorized_keys line forbids agent forwarding: log in with a key "
                       "that may forward (login.identity)")
        elif ag["keys"] == 0:
            out.append("  the link answers but the agent holds no keys: load the key into it on this computer")
        out += [f"  log: {t[:200]}" for t in tail]
    return ok, out


def status(cfg: dict, boxes: list[str], platform: str | None = None, deep: bool = False) -> tuple[list[str], int]:
    """One line per box and agent; deep (doctor): also what each problem means. rc 1 when any is down."""
    from . import bridge_watch
    lines, bad = [], 0
    closed = held_boxes(boxes)
    for box in boxes:
        b = cfg["boxes"][box]
        if box in closed:
            lines.append(f"{box}: held, not probed ({closed[box]}); its sessions stay down while that stands")
            continue
        if b.get("gh_pull") and (n := crash_loop(box)):
            bad += 1
            log = HOME_DIR / f"bridge-{box}-{GH_PULL}.log"
            tail = log.read_text(errors="replace").strip().splitlines()[-1:] if log.is_file() else []
            lines.append(f"{box} {GH_PULL}: CRASH LOOP (started {n} times in the last {CRASH_WINDOW_S // 60} min; "
                         f"its queued gh calls are not answered{'; log: ' + tail[0][:200] if tail else ''})")
        r = _run_box(box, probe_script(cfg, box))
        if r.returncode == 255:
            lines.append(f"{box}: unreachable from here ({r.stderr.strip()[-160:]})")
            bad += 1
            continue
        p = parse_probe(r.stdout)
        if not re.search(r"^block (yes|no)$", r.stdout, re.M):   # the probe did not run: unknown, not missing
            lines.append(f"{box}: could not check (link down or no answer; exit {r.returncode}"
                         f"{': ' + r.stderr.strip()[-160:] if r.stderr.strip() else ''})")
            bad += 1
            continue
        if not p["block"]:
            bad += 1
            lines.append(f"{box}: the ssh config block is missing (`ttp bridge setup {box}`)")
        if p["other_files"]:
            bad += 1
            lines.append(f"{box}: the socket dir holds files that are not sockets or links: {', '.join(p['other_files'])} "
                         "(nothing but agent links belongs there)")
        for an, a in b["agents"].items():
            ok, got = _agent_status(box, an, a, p, platform, deep)
            bad += not ok
            lines += got
    lines += bridge_watch.heal_lines(platform)
    lines.append(keep_awake_line(cfg, boxes, platform))
    return lines, 1 if bad else 0
