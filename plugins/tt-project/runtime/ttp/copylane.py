# SPDX-FileCopyrightText: © 2026 Tenstorrent USA, Inc.
# SPDX-License-Identifier: Apache-2.0
"""The bridge copy lane: bulk copies across an ssh forward share one limit on the host.

Every route from this host to a remote lab box that runs through an ssh forward on the loopback address
(or a ProxyJump through one) shares one slow link. `ttp copy rsync|scp ...` treats a copy to or from such a host
like this (config copy.*, handed to the copy as TTP_COPY_* by env()); config copy.lane is off until the release
flag copy_lane or the project turns it on:
- every such copy gets a rate cap (copy.rate_kbps, default 250 KB/s: rsync --bwlimit unless the caller set
  a lower one; scp -l) so logins keep working, and rsync --partial, with a retry loop that resumes after
  a cut (rsync exit 10, 12, 30, 35, 255). A try that ran past the login (CUT_S seconds or more) was cut mid-copy:
  before the next try the copy waits for the route to answer again (a BatchMode ssh `true` every POLL_ROUTE_S, up to
  copy.reconnect_s, default 300 s; 0 keeps the fixed backoff) and then pauses BACKOFF_S, so a bridge drop of a minute no longer ends it, and
  prints one line per resume (the try, and the MB already on the far side when one file goes into a folder `dst/`). Such
  waits and cuts do not use up the tries a failing login gets (3 for exit 255, 8 in all, counted in a row since the last cut; MAX_CUTS cuts end the copy); after copy.reconnect_s with no answer the copy ends with the
  last exit code;
- a plain scp (files, -r, -p, -P port, -q; local to one remote box or back) runs as rsync with the same cap and
  resume when rsync is on both ends (scp_as_rsync); any other scp stays scp and prints that a cut copy starts over;
- an upload that would send over copy.bulk_mb (default 50 MB) also takes one of copy.slots host-wide slots
  (default 1) in arrival order, for all projects; it never times out into running anyway. A tree over that size
  on the local files is sized again by an rsync dry run (the size of the files that differ, a changed big file counting whole, under the same rate cap): a small
  delta skips the queue, a dry run that fails or times out counts as bulk;
  An rsync that has held its slot over copy.slice_s (default 600 s; 0 never) while another copy waits is stopped,
  gives the slot up and lines up again behind the waiters, then resumes from its partial files: one long copy never
  keeps every other project's copies, small ones included, waiting for hours;
- an upload over copy.bulk_mb but at most copy.small_mb (default 256 MB; a tree whose dry run fails counts as its whole
  local size) takes the small turn instead: its own one slot and queue, which a longer copy never holds, so a short copy
  never waits behind a long one. Both turns use the one copy.rate_kbps cap. `ttp copy --status` prints each holder
  (project, pid, size, held for, rate, time left) and each waiter (project, size, since).
Downloads and copies under copy.bulk_mb skip the queue. A copy whose route does not cross a forward, a local copy and
copy.lane off run the real tool untouched.
An rsync between two remote hosts that config copy.sites (site name -> host names as callers here write them,
usually ssh aliases) puts in one site runs on the source box as `ssh SRC sh -c '... rsync ... DST:PATH'` (agent
forwarding off, BatchMode), DST being the destination's own host name in `ttp machines` (else the name as written):
no file data crosses the bridge, only the ssh control session does, so it takes no slot. On the box it holds a lock
per destination (flock, where the box has it), so a retry after the bridge drops waits for an rsync still running
there. A BatchMode login from the source box to the destination is tried first and its result kept per host pair.
When the source box cannot log in, the copy cannot run: plain rsync refuses two remote ends. It says so in one line
and exits NO_TRUST (7, a code rsync never uses), without creating a key or copying through this host. A source box
that does not answer, an unknown site, a source path the box's shell would have to expand (empty, `~`, a wildcard)
or a caller option or filter rule that names a local file runs the copy here as before.
A big file (over copy.bulk_mb) that has a public origin does not cross the bridge at all: the destination box downloads it
(curl or wget, no token or credential of any kind), checks its sha256 against the local file and moves it into
place; when anything fails the normal capped copy runs. An origin is the first line of a sidecar `<file>.url` (http or https,
no user, password or query) or, for a file in a Hugging Face hub cache, the hub's public resolve URL of its repo, revision
and path. The lane first asks that URL with an unauthenticated HEAD request and goes on only if the size matches.
copy.public_fetch (default on) turns it off.
"""
from __future__ import annotations

import ctypes
import hashlib
import http.client
import json
import os
import re
import shlex
import subprocess
import sys
import time
import urllib.error
import urllib.parse
import urllib.request

from . import netwait, timefmt, util

ENV_LANE, ENV_SLOTS, ENV_BULK, ENV_RATE = "TTP_COPY_LANE", "TTP_COPY_SLOTS", "TTP_COPY_BULK_MB", "TTP_COPY_RATE_KBPS"
ENV_SMALL = "TTP_COPY_SMALL_MB"   # copy.small_mb: the largest copy that takes the small turn
ENV_SLICE = "TTP_COPY_SLICE_S"   # copy.slice_s: how long a copy may hold a slot while another waits
ENV_RECONNECT = "TTP_COPY_RECONNECT_S"   # copy.reconnect_s: how long a cut copy waits for its route to answer again
ENV_PUBLIC = "TTP_COPY_PUBLIC_FETCH"   # copy.public_fetch: let the target box download a public file itself
ENV_SITES = "TTP_COPY_SITES"   # JSON {site: [host, ...]} from copy.sites, always set so a reload can empty it
TRUST_OK_S = 3600   # a box-to-box login check that worked is kept this long
TRUST_FAIL_S = 600   # one that failed, this long
TRUST_TIMEOUT_S = 35   # the whole check, both hops
TRUST_CONNECT_S = 10   # each hop's ssh connect
HOP_FAILED = 3   # the check's exit when the source box answered but could not log in to the destination
SSH_FAILED = 255
NO_TRUST = 7   # ttp copy's exit when two remote boxes of one site cannot copy because the source cannot log in to the destination
FLAG = "copy_lane"   # release flag (rollout.FLAGS): the lane is on in the rings that have it
MARK = "# tt-project rsync wrapper"
RESOURCE = "bridge-copy"
SMALL_RESOURCE = "bridge-copy-small"   # the small turn: one slot no copy over copy.small_mb takes
MB = 1 << 20
SUM_TIMEOUT_S = 600   # the remote sha256sum of a big file
HASH_KEEP = 200   # local file hashes kept
SIZE_TIMEOUT_S = 90   # the dry run that sizes a copy's delta
HEAD_TIMEOUT_S = 20   # the unauthenticated check that a file's origin is public
FETCH_TIMEOUT_S = 3600   # the target box's download of a public file (curl's own limit; ssh's is a little longer)
HF_SNAPSHOT = re.compile(r"/(models|datasets)--([^/]+)/snapshots/([^/]+)/(.+)$")   # a Hugging Face hub cache path
BULK_MB, SMALL_MB, RATE_KBPS, SLOTS, SLICE_S = 50, 256, 250, 1, 600
YIELDED = -1000   # _retrying: the copy stopped at the end of its slice and resumes in turn (no exit code is this)
YIELD_GRACE_S = 30   # an rsync told to stop gets this long to write its partial file before it is killed
RETRY_RC = (10, 12, 30, 35, 255)   # rsync: socket I/O, protocol stream, timeout, connection and ssh errors
TRIES, POLL_S, BACKOFF_S = 8, 2.0, 5.0
FAR_OPERAND = re.compile(r"^((?:[^@/:]+@)?)(\[[0-9a-fA-F:]+\]|[^@/:]+):")
MAX_SETTING, PROBE_S = 10 ** 7, 2 * TRUST_CONNECT_S   # the largest value a copy.* setting takes; one route probe
RECONNECT_S, CUT_S, POLL_ROUTE_S, MAX_CUTS = 300, 5.0, 10.0, 40   # a try shorter than CUT_S never got past its login
RSYNC_VALUE_LONG = {"--rsh", "--bwlimit", "--partial-dir", "--exclude", "--include", "--filter", "--files-from",
                    "--exclude-from", "--include-from", "--log-file", "--rsync-path", "--timeout", "--port",
                    "--compare-dest", "--copy-dest", "--link-dest", "--backup-dir", "--suffix", "--temp-dir",
                    "--max-size", "--min-size", "--chmod", "--chown", "--usermap", "--groupmap", "--out-format",
                    "--contimeout", "--address", "--sockopts", "--info", "--debug", "--read-batch",
                    "--write-batch", "--only-write-batch", "--block-size", "--modify-window", "--skip-compress",
                    "--remote-option", "--password-file", "--max-delete", "--log-file-format", "--checksum-choice",
                    "--cc", "--compress-choice", "--zc", "--compress-level", "--zl", "--outbuf", "--protocol",
                    "--iconv", "--checksum-seed", "--max-alloc", "--stop-after", "--stop-at", "--copy-as",
                    "--early-input"}
RSYNC_VALUE_SHORT = "efBMT@"   # these short rsync options take a value
SCP_VALUE_SHORT = "PilFcJoSD"


def env(cfg: dict | None) -> dict[str, str]:
    """The variables a run's or command's environment carries for a copy (config copy.*): the lane
    switch, the host-wide slots, the upload size (MB) over which a copy queues, the largest one (MB) the small turn takes,
    the rate cap (KB/s), the slice (s), the reconnect wait (s) and the sites."""
    c = (cfg or {}).get("copy")
    c = c if isinstance(c, dict) else {}
    out = {ENV_LANE: "1" if str(c.get("lane", False)).strip().lower() in ("1", "true", "on", "yes") else "0",
           ENV_SLOTS: str(int(util.num_in(c.get("slots", SLOTS), 1, 64, SLOTS))),
           ENV_BULK: str(int(util.num_in(c.get("bulk_mb", BULK_MB), 0, MAX_SETTING, BULK_MB))),
           ENV_SMALL: str(int(util.num_in(c.get("small_mb", SMALL_MB), 0, MAX_SETTING, SMALL_MB))),
           ENV_RATE: str(int(util.num_in(c.get("rate_kbps", RATE_KBPS), 0, MAX_SETTING, RATE_KBPS))),
           ENV_SLICE: str(int(util.num_in(c.get("slice_s", SLICE_S), 0, MAX_SETTING, SLICE_S))),
           ENV_RECONNECT: str(int(util.num_in(c.get("reconnect_s", RECONNECT_S), 0, MAX_SETTING, RECONNECT_S))),
           ENV_PUBLIC: "1" if str(c.get("public_fetch", True)).strip().lower() in ("1", "true", "on", "yes") else "0"}
    sites = c.get("sites")
    sites = {str(k): [h for h in v if isinstance(h, str)] for k, v in sites.items() if isinstance(v, list)} \
        if isinstance(sites, dict) else {}
    out[ENV_SITES] = json.dumps({k: v for k, v in sites.items() if v}, sort_keys=True)
    return out


def ring_gate(cfg: dict, project: str, raw: dict | None) -> dict:
    """Apply the `copy_lane` release flag to `cfg`, in place: a project its rings cover has `copy.lane` on.
    The project's own `copy.lane` wins as written."""
    from . import rollout
    try:
        if not rollout.own_setting(raw, rollout.FLAGS[FLAG]["key"]) and rollout.on(FLAG, project, raw):
            cfg.setdefault("copy", {})["lane"] = True
    except Exception:
        pass
    return cfg


def live_env() -> None:
    """Refresh this process's copy.* variables from the run's project config as it is now (Project.config(), the
    ring gate included, as the daemon resolves it), so a `ttp config` change reaches a run that started before
    it. A config that cannot be read leaves the variables the run started with."""
    base = os.environ.get("TTP_PROJECT")
    if not base:
        return
    try:
        from . import project
        p = project.Project(base)
        cfg = p.config() if p.exists() else None
        if cfg is not None and p.config_status != "unavailable":
            os.environ.update(env(cfg))
    except Exception:
        pass


def _setting(name: str, default: int) -> int:
    return int(util.num_in(util.as_float(os.environ.get(name), default), 0, MAX_SETTING, default))


def parse(tool: str, args: list[str]) -> tuple[list[int], dict[str, str]]:
    """(the indexes in `args` of its operands, the options given with their values) for rsync or scp: a bare
    `--` ends the options; an option that takes a value (a short one, or a long one without `=`) keeps the next word.
    rsync's filter rules (-f, --filter) are all kept, one per line."""
    long_value = RSYNC_VALUE_LONG if tool == "rsync" else set()
    short_value = RSYNC_VALUE_SHORT if tool == "rsync" else SCP_VALUE_SHORT
    ops, given, i, ended = [], {}, 0, False

    def put(k: str, v: str) -> None:
        given[k] = f"{given[k]}\n{v}" if tool == "rsync" and k in FILTER_OPTS and k in given else v
    while i < len(args):
        a = args[i]
        if ended or a == "-" or not a.startswith("-"):
            ops.append(i)
        elif a == "--":
            ended = True
        elif a.startswith("--"):
            k, eq, v = a.partition("=")
            if not eq and k in long_value and i + 1 < len(args):
                i += 1
                v = args[i]
            put(k, v)
        else:
            for n, ch in enumerate(a[1:], 1):
                if ch not in short_value:
                    given["-" + ch] = ""
                    continue
                rest = a[n + 1:]
                if not rest and i + 1 < len(args):
                    i += 1
                    rest = args[i]
                put("-" + ch, rest)
                break
        i += 1
    return ops, given


def remote_host(operand: str, user: bool = False) -> str | None:
    """The host of `[user@]host:path` (with its `user@` when `user`), None for a local path, an rsync:// url or a
    host::module."""
    if operand.startswith(("/", "./", "../", "rsync://")) or "::" in operand:
        return None
    m = FAR_OPERAND.match(operand)
    return (m.group(1) if user else "") + m.group(2) if m else None


def far_path(operand: str) -> str:
    """The path of a `[user@]host:path` operand, split where remote_host splits it (an IPv6 host sits in brackets)."""
    m = FAR_OPERAND.match(operand)
    return operand[m.end():] if m else operand


def crosses_bridge(host: str, ssh_words: list[str] | None = None, depth: int = 3) -> bool:
    """Whether ssh reaches `host` through the loopback address: its resolved name is one (`ssh -G`, which
    reads the config and connects nowhere), or its ProxyJump or ProxyCommand names one, directly or by an alias
    whose own route does. Any trouble asking is False: the copy then runs untouched."""
    try:
        out = subprocess.run([*(ssh_words or ["ssh"]), "-G", host], capture_output=True, text=True, timeout=15,
                             stdin=subprocess.DEVNULL).stdout
    except (OSError, subprocess.SubprocessError):
        return False
    got = {k: v for k, _, v in (ln.partition(" ") for ln in out.splitlines())}
    if netwait.loopback(got.get("hostname", "")):
        return True
    cmd = got.get("proxycommand", "none")
    if cmd != "none":
        try:
            words = shlex.split(cmd)
        except ValueError:
            words = cmd.split()
        hop = next((netwait._ssh_target(words[i + 1:]) for i, w in enumerate(words) if os.path.basename(w) == "ssh"), "")
        if hop and depth > 0 and (netwait.loopback(hop) or crosses_bridge(hop, ssh_words, depth - 1)):
            return True
        if any(netwait.loopback(x) for w in words for x in re.split(r"[,=:]", w) if x):
            return True
    jump = got.get("proxyjump", "none")
    if jump == "none" or depth <= 0:
        return False
    return any(netwait.loopback(h := netwait._hop_host(hop)) or crosses_bridge(h, ssh_words, depth - 1)
               for hop in jump.split(","))


LOCAL_FILE_OPTS = {"-e", "--rsh", "--files-from", "--exclude-from", "--include-from", "--read-batch",
                   "--write-batch", "--only-write-batch", "--log-file", "--password-file"}   # name a local command or file: not for the box
FILTER_OPTS = ("-f", "--filter")
MERGE_RULE = re.compile(r"\s*(merge[ ,_]|\.)")   # a filter rule that reads a file here (rsync's `merge FILE`, `. FILE`)


def site_mates(host: str) -> list[str]:
    """The other hosts config copy.sites (kept in the environment) lists under a site `host` is in."""
    sites = util.loads_dict(os.environ.get(ENV_SITES))
    return [h for v in sites.values() if isinstance(v, list) and host in v for h in v if h != host]


def same_site(a: str, b: str) -> bool:
    """Whether config copy.sites lists the two different hosts under one site."""
    return b in site_mates(a)


def _far_shell_expands(path: str) -> bool:
    """True for a far path the far shell would have to expand (empty, `~`, a glob): never passed on as it is."""
    return not path or path[0] == "~" or bool(set(path) & set("*?["))


def box_to_box(tool: str, args: list[str], ops: list[int], given: dict[str, str], ssh: list[str]) -> list[str] | None:
    """The command that runs this rsync on its source box (`ssh SRC sh -c '... rsync ... DST:PATH'`), None when the
    copy is not from one remote host to another of the same site, names a local file or command, has a source path
    the box's shell would have to expand, or the source box did not answer; [] when it cannot log in to the destination."""
    if tool != "rsync" or not ops[:-1] or LOCAL_FILE_OPTS & set(given) or \
            any(MERGE_RULE.match(r) for k in FILTER_OPTS for r in given.get(k, "").split("\n")):
        return None
    pre = [re.match(r"^([^/:\[]+):", args[i]) for i in ops]   # [user@]host:, a bracketed address aside
    if not all(pre):
        return None
    srcs, to = {m.group(1) for m in pre[:-1]}, remote_host(args[ops[-1]]) or ""
    hosts = {remote_host(args[i]) for i in ops[:-1]}   # None: a `host::module` or rsync:// source
    paths = [args[i][m.end():] for i, m in zip(ops[:-1], pre)]
    if len(srcs) != 1 or len(hosts) != 1 or None in hosts or not same_site(next(iter(hosts)), to) or \
            any(_far_shell_expands(p) for p in paths):
        return None
    from . import machines
    dst = pre[-1].group(1)[:-len(to)] + str((machines.load().get(to) or {}).get("hostname") or to)   # [user@]its own name
    into = dst + args[ops[-1]][pre[-1].end() - 1:]
    inner = list(args)
    for i, p in zip(ops, [*paths, into]):
        inner[i] = p
    inner = ["rsync", "-e", "ssh -o BatchMode=yes -o ForwardAgent=no", *capped(tool, inner, given, _setting(ENV_RATE, RATE_KBPS))]
    src = srcs.pop()
    rc = trusted(ssh, src, dst)
    if rc == HOP_FAILED:
        print(f"ttp copy: cannot copy from {src} to {dst}: {src} cannot log in to {dst}, and a copy between two remote "
              f"boxes needs that box-to-box trust; no key is created and no hop through this host is offered "
              f"(exit {NO_TRUST})", file=sys.stderr, flush=True)
        return []
    if rc:
        return None
    lock = f'"${{TMPDIR:-/tmp}}/ttp-copy-$(id -u)-{hashlib.sha1(into.encode()).hexdigest()[:12]}.lock"'
    box = f"command -v flock >/dev/null && set -- flock {lock}; exec \"$@\" {shlex.join(inner)}"
    return [*ssh, "-n", "-a", "-o", "BatchMode=yes", "-o", "ForwardAgent=no", src, shlex.join(["sh", "-c", box])]


def trusted(ssh: list[str], src: str, dst: str) -> int:
    """0 when a BatchMode login from `src` to `dst` works, HOP_FAILED when it does not, asked once per host pair and
    kept for an hour (a failure for ten minutes) in the shared locks folder. A source box that does not answer at all
    returns the ssh exit and is not kept."""
    from . import project, shared
    path, key, now = shared.root() / "copy-trust.json", f"{src} {dst}", time.time()
    seen = util.read_dict(path).get(key)
    if isinstance(seen, dict) and now - util.as_float(seen.get("at"), 0) < (TRUST_OK_S if seen.get("ok") else TRUST_FAIL_S):
        return 0 if seen.get("ok") else HOP_FAILED
    hop = ["-a", "-o", "BatchMode=yes", "-o", "ForwardAgent=no", "-o", f"ConnectTimeout={TRUST_CONNECT_S}"]   # -a beats a caller's -A
    try:
        rc = subprocess.run([*ssh, *hop, src, shlex.join(["ssh", *hop, dst, "true"]) + f" || exit {HOP_FAILED}"],
                            stdin=subprocess.DEVNULL, capture_output=True, timeout=TRUST_TIMEOUT_S).returncode
    except (OSError, subprocess.SubprocessError):
        rc = SSH_FAILED
    if rc not in (0, HOP_FAILED):   # the source box itself did not answer: nothing learned, ask again next time
        print(f"ttp copy: {src} did not answer (exit {rc}); running the copy here as before", file=sys.stderr, flush=True)
        return rc
    try:
        with util.flocked(path.with_suffix(".lock")):   # the other checks' answers kept since we read
            project.write_json(path, {**util.read_dict(path), key: {"at": now, "ok": rc == 0}})
    except OSError:
        pass
    return rc


def local_mb(paths: list[str], over_mb: float, max_files: int = 200000) -> float:
    """The size in MB of local files and trees, counted until it passes `over_mb` (or `max_files` entries,
    counted as over): enough to say bulk or not."""
    total, seen, limit = 0, 0, over_mb * MB
    for p in paths:
        if os.path.isdir(p):
            walk = ((d, fs) for d, _, fs in os.walk(p))
        else:
            walk = [(os.path.dirname(p) or ".", [os.path.basename(p)])]
        for d, files in walk:
            for f in files:
                seen += 1
                try:
                    total += os.lstat(os.path.join(d, f)).st_size
                except OSError:
                    pass
                if total > limit or seen > max_files:
                    return over_mb + 1
    return total / MB


def local_sha(path: str) -> str:
    """The sha256 of a local file, kept per path, size and mtime in the shared locks folder."""
    from . import project, shared
    st = os.stat(path)
    cache, key = shared.root() / "copy-hashes.json", f"{os.path.realpath(path)} {st.st_size} {st.st_mtime_ns}"
    if isinstance(seen := util.read_dict(cache).get(key), str):
        return seen
    h = hashlib.sha256()
    with open(path, "rb") as f:
        while chunk := f.read(MB):
            h.update(chunk)
    try:
        with util.flocked(cache.with_suffix(".lock")):
            project.write_json(cache, {**dict(list(util.read_dict(cache).items())[-HASH_KEEP:]), key: h.hexdigest()})
    except OSError:
        pass
    return h.hexdigest()


def _ssh_run(ssh: list[str], host: str, words: list[str], timeout: float) -> subprocess.CompletedProcess | None:
    """`words` run on `host` (BatchMode, no agent forwarding, no stdin); None when ssh could not run or timed out."""
    try:
        return subprocess.run([*ssh, "-n", "-a", "-o", "BatchMode=yes", "-o", "ForwardAgent=no", "-o",
                               f"ConnectTimeout={TRUST_CONNECT_S}", host, shlex.join(words)],
                              stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=timeout)
    except (OSError, subprocess.SubprocessError):
        return None


def remote_sums(ssh: list[str], host: str, paths: list[str]) -> dict[str, str]:
    """{path: sha256} of the files among `paths` that exist on `host` (one ssh call); {} when it cannot be asked."""
    if (done := _ssh_run(ssh, host, ["sha256sum", "--", *paths], SUM_TIMEOUT_S)) is None:
        return {}
    out = done.stdout
    return {p: h for h, _, p in (line.partition("  ") for line in out.splitlines()) if p}


def public_origin(path: str) -> str | None:
    """The public URL a local file came from: the first line of a sidecar `<path>.url`, else the Hugging Face resolve
    URL of a hub cache path (models-- or datasets--, under snapshots/<revision>/). Only http(s) URLs with no
    user, password or query (nothing that carries a credential) count."""
    url = None
    try:
        with open(path + ".url", encoding="utf-8") as f:
            url = f.readline(2048).strip()
    except (OSError, UnicodeDecodeError):
        if m := HF_SNAPSHOT.search(os.path.abspath(path)):   # abspath: the cache's symlink, not the blob it points to
            kind, repo, rev, rest = m.groups()
            url = "/".join(["https://huggingface.co", *(["datasets"] if kind == "datasets" else []),
                            repo.replace("--", "/"), "resolve", rev, urllib.parse.quote(rest)])
    if not url:
        return None
    try:
        u = urllib.parse.urlsplit(url)
        host = u.hostname
    except ValueError:
        return None
    return url if u.scheme in ("http", "https") and host and not (u.username or u.password or u.query or u.fragment) else None


class _KeepHead(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *a, **kw):
        new = super().redirect_request(*a, **kw)
        if new:
            new.method = "HEAD"   # urllib turns a redirected HEAD into a GET
        return new


def _head(url: str) -> tuple[int, str | None] | None:
    """(size in bytes, sha256 or None) of the file at `url` from an unauthenticated HEAD request (redirects followed; no
    token, cookie or auth header is ever sent). The sha256 is the origin's own (a Hugging Face X-Linked-Etag), when it
    gives one. None unless the answer is a plain 200 with a length."""
    try:
        with urllib.request.build_opener(_KeepHead).open(urllib.request.Request(url, method="HEAD"), timeout=HEAD_TIMEOUT_S) as r:
            if r.status != 200 or not r.headers.get("Content-Length"):
                return None
            etag = (r.headers.get("X-Linked-Etag") or "").removeprefix("W/").strip('"').lower()
            return int(r.headers["Content-Length"]), etag if re.fullmatch("[0-9a-f]{64}", etag) else None
    except (OSError, ValueError, urllib.error.URLError, http.client.HTTPException):
        return None


# On the box: download to a temp file beside the destination, check the sha256, move it into place; any failure leaves nothing.
FETCH_SCRIPT = (
    'dst=$1; case "$dst" in */) f=$dst$4;; *) if [ -d "$dst" ]; then f=$dst/$4; else f=$dst; fi;; esac; '
    't=$f.ttp-fetch.$$; trap \'rm -f "$t"\' EXIT; trap \'exit 1\' HUP TERM; '
    'if command -v curl >/dev/null 2>&1; then curl -q -fsSL --connect-timeout 20 -m "$5" -o "$t" "$2"; '
    'elif command -v wget >/dev/null 2>&1; then timeout "$5" wget -q -T 60 --tries=1 -O "$t" "$2"; else exit 127; fi && '
    'echo "$3  $t" | sha256sum -c - >/dev/null 2>&1 && mv -f "$t" "$f"')


def fetch_public(ssh: list[str], target: str, path: str, p: str, sha: str) -> bool:
    """Whether the box `target` now holds local file `p` at `path`, downloaded there from its public origin
    (see `public_origin`; the origin's size, and its sha256 when it gives one, must match the file's) and checked against its sha256 `sha`; the bridge
    carries only the ssh session. False when the file has no public origin or any step fails, and nothing is left on the box."""
    if not (url := public_origin(p)) or path.startswith("~") or not (head := _head(url)):
        return False
    if head[0] != os.path.getsize(p) or head[1] not in (None, sha):   # the origin's size, and its sha256 when it gives one
        return False
    done = _ssh_run(ssh, target, ["sh", "-c", FETCH_SCRIPT, "sh", path or "./", url, sha, os.path.basename(p), str(FETCH_TIMEOUT_S)],
                    FETCH_TIMEOUT_S + 120)
    if done is not None and done.returncode == 0:
        return True
    print(f"ttp copy: {target} could not fetch {p} from its public origin; copying it", file=sys.stderr, flush=True)
    return False


def already_there(tool: str, args: list[str], ops: list[int], ssh: list[str], bulk: int) -> list[str] | None:
    """For an upload of local files, `args` without each source over `bulk` MB that is already on the
    destination with the same sha256 (skipped), or, for rsync, on a host of its site at the same path (copied box-to-box from there,
    which uses no bridge), or a public file the destination fetches itself (`fetch_public`; config copy.public_fetch);
    None when no source is left to send. A reroute that fails leaves its file in `args`."""
    dst = args[ops[-1]]
    target, path = dst.split(":", 1)
    big = {i: args[i] for i in ops[:-1] if os.path.isfile(args[i]) and os.path.getsize(args[i]) > bulk * MB}
    where = {i: [path + os.path.basename(p)] if path.endswith("/") or not path else [path, f"{path}/{os.path.basename(p)}"]
             for i, p in big.items()}
    wanted = sorted({c for v in where.values() for c in v})
    sums, done = {target: remote_sums(ssh, target, wanted)} if big else {}, set()
    for i, p in big.items():
        try:
            sha = local_sha(p)
        except OSError:
            continue
        found = lambda host: next((c for c in where[i] if sums[host].get(c) == sha), None)   # noqa: E731
        if found(target):
            print(f"ttp copy: {p} is already on {target} (same sha256); not copying it", file=sys.stderr, flush=True)
            done.add(i)
            continue
        for mate in site_mates(remote_host(dst) or "") if tool == "rsync" else ():
            if mate not in sums:
                sums[mate] = remote_sums(ssh, mate, wanted)
            if not (there := found(mate)):
                continue
            sub = [a for k, a in enumerate(args) if k not in ops] + [f"{mate}:{there}", dst]
            sub_ops, given = parse("rsync", sub)
            if (direct := box_to_box("rsync", sub, sub_ops, given, ssh)) and _retrying(direct, TRIES) == 0:
                print(f"ttp copy: {p} is on {mate} (same sha256); copied from there, not across the bridge",
                      file=sys.stderr, flush=True)
                done.add(i)
                break
        if (i not in done and _setting(ENV_PUBLIC, 1) and (len(ops) == 2 or not path or path.endswith("/"))   # several sources: a directory
                and fetch_public(ssh, target, path, p, sha)):
            print(f"ttp copy: {target} fetched {p} from its public origin (same sha256); not copying it", file=sys.stderr, flush=True)
            done.add(i)
    return None if done.issuperset(ops[:-1]) else [a for k, a in enumerate(args) if k not in done]


def _unquiet(args: list[str]) -> list[str]:
    """`args` without rsync's quiet flag (-q, --quiet, q in a short cluster): it hides the stats the dry run needs.
    Operands, paths after `--` and the value of an option that takes one (as `parse` reads them) stay as given."""
    out, i = [], 0
    while i < len(args):
        a = args[i]
        i += 1
        if a == "--":
            return out + [a, *args[i:]]
        if a == "--quiet":
            continue
        if a.startswith("--") or a == "-" or not a.startswith("-"):
            out.append(a)
            takes = a.startswith("--") and "=" not in a and a in RSYNC_VALUE_LONG
        else:
            head = re.match(f"[^{RSYNC_VALUE_SHORT}]*", a[1:]).group()
            rest = a[1 + len(head):]
            takes = len(rest) == 1
            if cluster := head.replace("q", "") + rest:
                out.append("-" + cluster)
        if takes and i < len(args):
            out.append(args[i])
            i += 1
    return out


def delta_mb(argv: list[str]) -> float | None:
    """The MB of changed files an rsync `argv` (already rate capped) would send, from its dry run's stats; None when
    the dry run fails, times out or prints no byte total (an rsync that lacks `--no-human-readable`; the caller
    then treats the copy as bulk)."""
    try:
        done = subprocess.run([argv[0], "--dry-run", "--stats", "--no-human-readable", "--info=stats2", *_unquiet(argv[1:])],
                              capture_output=True, text=True, timeout=SIZE_TIMEOUT_S, stdin=subprocess.DEVNULL,
                              preexec_fn=_child_dies_with_us)
    except (OSError, subprocess.SubprocessError):
        return None
    m = re.search(r"^Total transferred file size: ([\d,]+) bytes", done.stdout, re.M)
    return int(m.group(1).replace(",", "")) / MB if done.returncode == 0 and m else None


def _kbps(v: str) -> float | None:
    """rsync's --bwlimit value in KB/s: a number with an optional K, M or G (default K)."""
    m = re.match(r"^(\d+(?:\.\d+)?)([KMGkmg]?)(?:i?[Bb])?$", v.strip())
    return float(m.group(1)) * {"": 1, "k": 1, "m": 1024, "g": 1048576}[m.group(2).lower()] if m else None


def capped(tool: str, args: list[str], given: dict[str, str], rate: int) -> list[str]:
    """`args` with the rate cap and, for rsync, --partial: a caller's lower limit (and its own partial
    setting) stays; rsync's --bwlimit and scp's -l (kbit/s) become the cap otherwise."""
    out, found = list(args), False
    for i, a in enumerate(out):
        if tool == "rsync" and (a == "--bwlimit" or a.startswith("--bwlimit=")):
            found = True
            k = _kbps(a.partition("=")[2] if "=" in a else out[i + 1] if i + 1 < len(out) else "")
            if rate and (k is None or k == 0 or k > rate):
                if "=" in a:
                    out[i] = f"--bwlimit={rate}"
                elif i + 1 < len(out):
                    out[i + 1] = str(rate)
        elif tool == "scp" and (a == "-l" or re.fullmatch(r"-l\d+(\.\d+)?", a)):
            found = True
            joined = a != "-l"
            if rate and not 0 < util.as_float(a[2:] if joined else out[i + 1] if i + 1 < len(out) else "", 0) <= rate * 8:
                if joined:
                    out[i] = f"-l{rate * 8}"
                elif i + 1 < len(out):
                    out[i + 1] = str(rate * 8)
    pre = [] if found or not rate else ([f"--bwlimit={rate}"] if tool == "rsync" else ["-l", str(rate * 8)])
    if tool == "rsync" and not {"--partial", "--no-partial", "--partial-dir", "-P"} & set(given):
        pre.append("--partial")
    return [*pre, *out]


def real_tool(name: str) -> str | None:
    """The first `name` on PATH that is not a harness rsync wrapper (it carries MARK)."""
    for d in os.environ.get("PATH", "").split(":"):
        c = os.path.join(d or ".", name)
        if os.access(c, os.X_OK) and not os.path.isdir(c):
            try:
                with open(c, "rb") as f:
                    if MARK.encode() in f.read(600):
                        continue
            except OSError:
                pass
            return c
    return None


def _child_dies_with_us() -> None:   # PR_SET_PDEATHSIG: a killed ttp copy takes its rsync, and so the slot's use, with it
    try:
        ctypes.CDLL("libc.so.6", use_errno=True).prctl(1, 15)
    except (OSError, AttributeError):
        pass


def _paths(resource: str) -> list:
    from . import locks, shared
    return locks.slot_paths(shared.root(), resource, _setting(ENV_SLOTS, SLOTS) if resource == RESOURCE else 1)


def _held(r: dict) -> str:
    """One holder of a turn: project, pid, size (its holder text), how long it has held the slot and, when it has a
    rate, about (at least, for a size counted only up to the cap) how long it has left, counting the time it held the slot before a yield (sent_s)."""
    from . import locks
    mins = max(0.0, time.time() - util.as_float(r.get("since"), 0)) / 60
    out = f"{' '.join(str(x) for x in (locks.project_of(r), r.get('holder')) if x)} for {int(mins)} min"
    mb, rate = util.as_float(r.get("mb"), 0), util.as_float(r.get("rate_kbps"), 0)
    if rate:
        out += f" at {rate:.0f} KB/s"
    if mb and rate:
        left = mb * 1024 / rate / 60 - mins - util.as_float(r.get("sent_s"), 0) / 60
        out += f", {'about' if r.get('exact', True) else 'at least'} {max(0, left):.0f} min left"
    return out


def slot_status(resource: str = RESOURCE) -> str:
    """A turn's state in one line: each holder (_held) and how many copies wait."""
    from . import locks, shared
    held = [_held(r) for r in locks.holder_records(_paths(resource))]
    return f"held by {'; '.join(held) or 'another copy'}; {len(locks.queued(shared.root(), resource))} waiting"


def status_lines() -> list[str]:
    """`ttp copy --status`: one line per holder of each turn and one per waiter (project, its text, since)."""
    from . import locks, shared
    live_env()
    out = []
    for res, turn in ((RESOURCE, "bulk"), (SMALL_RESOURCE, "small")):
        paths = sorted(shared.root().glob(f"{res}.[0-9]*.lock"))
        out += [f"{turn} turn: holds: {_held(r)}" for r in locks.holder_records(paths)]
        for t in locks.queued(shared.root(), res):
            try:
                text = t.read_text()
            except OSError:   # it left the queue meanwhile
                continue
            try:
                rec = util.loads_dict(locks._owner_file(t).read_text())
            except OSError:
                rec = {}
            since = timefmt.short(locks._arrival(t), None)
            out.append(f"{turn} turn: waits: {' '.join(str(x) for x in (locks.project_of(rec), text) if x)} since {since}")
    return out


def _wait_turn(who: str, resource: str = RESOURCE, extra: dict | None = None):
    """The open slot file of `resource` once it is this process's turn in arrival order; no time limit."""
    from . import locks, shared
    locks_dir = shared.root()
    paths = _paths(resource)
    try:
        ticket = locks.enqueue(locks_dir, resource, who)
    except OSError:   # no queue: plain polling
        ticket = None
    told = False
    try:
        while True:
            if ticket and locks.dropped(ticket):   # the queue lost our place: line up again
                ticket = locks.enqueue(locks_dir, resource, who)
            f = (locks.take_in_turn(locks_dir, resource, ticket, paths, who, "bridge copy", extra=extra) if ticket
                 else locks.try_take(paths, who, "bridge copy", extra=extra))
            if f:
                return f
            if not told:
                told = True
                ahead = len(locks.queued(locks_dir, resource)) - 1 if ticket else 0
                turn = "small" if resource == SMALL_RESOURCE else "bulk"
                print(f"ttp copy: waiting for the bridge copy lane's {turn} turn ({ahead} ahead; {slot_status(resource)})",
                      file=sys.stderr, flush=True)
            time.sleep(POLL_S)
    finally:
        locks.dequeue(ticket)


def _slice_over(who: str, slice_s: float, resource: str = RESOURCE):
    """A test for `_rsync_once`: whether the copy `who`, taking its slot now, has held it past `slice_s` seconds with
    a copy waiting and no other holder older (with several slots only the longest holder gives way)."""
    from . import locks, shared
    end = time.time() + slice_s

    def over() -> bool:
        if time.time() < end or not locks.queued(shared.root(), resource):
            return False
        recs = locks.holder_records(_paths(resource))
        mine = next((r for r in recs if r.get("holder") == who), None)
        return not mine or all(float(r.get("since") or 0) >= float(mine.get("since") or 0) for r in recs)
    over.resource = resource
    return over


def _rsync_once(argv: list[str], over=None) -> int:
    """Run `argv` to its end. Once `over()` holds, stop it (SIGTERM, then SIGKILL after YIELD_GRACE_S) and
    return YIELDED; else its exit code."""
    proc = subprocess.Popen(argv, preexec_fn=_child_dies_with_us)
    while True:
        try:
            return proc.wait(timeout=POLL_S)
        except subprocess.TimeoutExpired:
            pass
        if over is None or not over():
            continue
        if proc.poll() is not None:   # it ended on its own meanwhile: its own code stands
            return proc.returncode
        print(f"ttp copy: yielding the bridge copy lane ({slot_status(getattr(over, 'resource', RESOURCE))}); it resumes in turn",
              file=sys.stderr, flush=True)
        proc.terminate()
        try:
            proc.wait(timeout=YIELD_GRACE_S)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait()
        return 0 if proc.returncode == 0 else YIELDED


def scp_as_rsync(args: list[str], ops: list[int], given: dict[str, str], hosts: list[str | None]) -> list[str] | None:
    """The rsync words for a plain scp (files, -r, -p, -P port, -q; local to one remote box or back), else None: rsync
    must be on both ends and put each file where scp does. The far box answers that in one ssh call: with -r an upload
    goes to a folder given with a trailing slash that exists there, a download into an existing local folder, and no
    source has a trailing slash; without -r no source is a folder (scp refuses one, rsync skips it and exits 0)."""
    up = bool(hosts[-1]) and not any(hosts[:-1])
    down = not hosts[-1] and all(hosts[:-1]) and len(set(hosts[:-1])) == 1
    srcs, dst, port = [args[i] for i in ops[:-1]], args[ops[-1]], given.get("-P", "")
    if len(ops) < 2 or not (up or down) or set(given) - {"-r", "-p", "-P", "-q"} or port and not port.isdigit() or \
            not real_tool("rsync"):
        return None
    check = ["command -v rsync >/dev/null"]
    if "-r" in given:
        if any(x.endswith("/") for x in srcs) or down and not os.path.isdir(dst) or up and not dst.endswith("/"):
            return None
        check += [f"test -d {shlex.quote(far_path(dst))}"] if up else []
    elif up:
        if any(os.path.isdir(x) for x in srcs):
            return None
    elif any(_far_shell_expands(far_path(x)) for x in srcs):
        return None
    else:
        check += [f"! test -d {shlex.quote(far_path(x))}" for x in srcs]
    ssh = ["ssh", *(["-p", port] if port else [])]
    r = _ssh_run(ssh, next(h for h in hosts if h), ["sh", "-c", " && ".join(check)], PROBE_S)
    if r is None or r.returncode:
        return None
    return [*(["-r"] if "-r" in given else []), "-L", *(["-tp"] if "-p" in given else []), *(["-q"] if "-q" in given else []),
            "-e", shlex.join(ssh), *(args[i] for i in ops)]   # -L: scp follows symlinks


def _await_route(ssh: list[str], host: str, limit_s: float) -> float | None:
    """Wait until `host` answers a BatchMode ssh `true`, probing every POLL_ROUTE_S for at most `limit_s`; the seconds
    waited, None when it never answered."""
    start = time.monotonic()
    while True:
        r = _ssh_run(ssh, host, ["true"], PROBE_S)
        if r is not None and r.returncode == 0:
            return time.monotonic() - start
        if time.monotonic() - start >= limit_s:
            return None
        time.sleep(POLL_ROUTE_S)


def _far_mb(ssh: list[str], host: str, path: str) -> str:
    """` (N MB already there)` from the size of the upload's target on its host, empty when unknown."""
    r = _ssh_run(ssh, host, ["du", "-sb", "--", path], PROBE_S)
    size = r.stdout.split()[:1] if r is not None and r.returncode == 0 else []
    return f" ({int(size[0]) / MB:.0f} MB already there)" if size and size[0].isdigit() else ""


def _retrying(argv: list[str], tries: int, over=None, route: tuple[list[str], str, str | None] | None = None) -> int:
    """Run `argv`; after a cut transport run it again (it resumes); the last exit code. YIELDED when `over()` stopped
    it (_rsync_once). A try that ran CUT_S or longer was cut mid-copy, not refused at the login: with copy.reconnect_s
    set and a `route` (ssh words, host, an upload's target path on it), the next try waits for the host to answer
    again (a drop of the bridge lasts a minute, a login that fails does not come back), then BACKOFF_S more, so a far
    side that fails after seconds is not rerun back to back. Cuts count apart: MAX_CUTS of them end the copy, and
    `tries` (3 for exit 255) counts the tries that failed at once in a row since the last cut."""
    reconnect_s, quick, cuts, n = _setting(ENV_RECONNECT, RECONNECT_S), 0, 0, 1
    tool = os.path.basename(argv[0])
    while True:
        start = time.monotonic()
        rc = _rsync_once(argv, over)
        if rc == YIELDED:
            return rc
        rc = 128 - rc if rc < 0 else rc   # killed by a signal: the shell's 128+signal
        if rc not in RETRY_RC:
            return rc
        cut = bool(reconnect_s and route) and time.monotonic() - start >= CUT_S
        quick, cuts, n = 0 if cut else quick + 1, cuts + cut, n + 1
        if quick == tries or rc == 255 and quick == 3 or cuts == MAX_CUTS:   # a login that fails is not worth 8 tries
            return rc
        if not cut:
            print(f"ttp copy: {tool} cut (exit {rc}); resuming, try {n}", file=sys.stderr, flush=True)
            time.sleep(min(BACKOFF_S * quick, 6 * BACKOFF_S))
            continue
        ssh, host, target = route
        if (waited := _await_route(ssh, host, reconnect_s)) is None:
            print(f"ttp copy: {tool} cut (exit {rc}) and {host} did not answer for {reconnect_s} s; giving up",
                  file=sys.stderr, flush=True)
            return rc
        print(f"ttp copy: {tool} cut (exit {rc}); {host} answers again after {waited:.0f} s; resuming, try {n}"
              f"{_far_mb(ssh, host, target) if target else ''}", file=sys.stderr, flush=True)
        time.sleep(BACKOFF_S)


def _far_file(args: list[str], ops: list[int], given: dict) -> str | None:
    """Where one source sent into a far folder leaves its partial file, else None (not known)."""
    if len(ops) != 2:
        return None
    dst, src = far_path(args[ops[-1]]), os.path.basename(args[ops[0]])
    return dst + src if dst.endswith("/") and src and not {"--partial-dir", "-R", "--relative"} & set(given) else None


def run(tool: str, args: list[str]) -> int:
    """Run `tool args` as the module says; the real tool's exit code (the last try's, after retries)."""
    live_env()
    real = real_tool(tool)
    if not real:
        print(f"{tool}: not found on PATH", file=sys.stderr)
        return 127
    plain = lambda: os.execv(real, [tool, *args])   # noqa: E731 (the call as it was; it does not return)
    if os.environ.get(ENV_LANE) != "1" or tool not in ("rsync", "scp"):
        return plain()
    ops, given = parse(tool, args)
    hosts = [remote_host(args[i]) for i in ops]
    logins = [remote_host(args[i], True) for i in ops]   # what ssh is told: the route probes log in as the caller does
    if not any(hosts):
        return plain()
    try:
        ssh = shlex.split(given.get("-e") or given.get("--rsh") or os.environ.get("RSYNC_RSH", "") or "ssh") \
            if tool == "rsync" else ["ssh", *(w for f in ("-F", "-J", "-o") if f in given for w in (f, given[f]))]
    except ValueError:
        return plain()
    if tool == "scp" and {"-S", "-D"} & set(given) or not ssh or os.path.basename(ssh[0]) != "ssh":
        return plain()
    direct = box_to_box(tool, args, ops, given, ssh)
    if direct == []:
        return NO_TRUST
    route = (ssh, next(h for h in logins if h), None)   # a cut copy waits for this host (the source box, when direct)
    if direct:
        return _retrying(direct, TRIES, route=route)
    if not any(crosses_bridge(h, ssh) for h in dict.fromkeys(h for h in hosts if h)):
        return plain()
    if tool == "scp":
        if conv := scp_as_rsync(args, ops, given, logins):
            tool, real, args = "rsync", real_tool("rsync"), conv
            ops, given = parse(tool, args)
            ssh = shlex.split(given["-e"])
            route = (ssh, route[1], None)
        else:
            print("ttp copy: this scp copy runs as scp, not rsync (rsync needs plain scp options and rsync on both ends): "
                  "a cut copy starts over", file=sys.stderr, flush=True)
    upload = hosts[-1] is not None and not any(hosts[:-1]) and len(ops) > 1
    bulk, small = _setting(ENV_BULK, BULK_MB), _setting(ENV_SMALL, SMALL_MB)
    cap, rate = max(bulk, small), _setting(ENV_RATE, RATE_KBPS)
    if upload and bulk and not {"-n", "--dry-run", "--remove-source-files", "-R", "--relative",
                                "--list-only", "--write-batch", "--only-write-batch"} & set(given):
        if (args := already_there(tool, args, ops, ssh, bulk)) is None:
            return 0
        ops, given = parse(tool, args)
    mb = local_mb([args[i] for i in ops[:-1]], cap) if upload else 0.0
    exact = mb <= cap   # local_mb stops counting past the cap
    queue = upload and (not bulk or mb > bulk)
    argv = [real, *capped(tool, args, given, rate)]
    stdin_list = "-" in (given.get("--files-from"), given.get("--exclude-from"), given.get("--include-from"))
    if queue and bulk and tool == "rsync" and not stdin_list:   # a big tree may still carry a small delta
        delta = delta_mb(argv)
        queue = delta is None or delta > bulk
        mb, exact = (mb, exact) if delta is None else (delta, True)
        if not queue:
            print(f"ttp copy: sending {delta:.1f} MB of a larger tree rate capped, without the bridge copy lane's slot",
                  file=sys.stderr, flush=True)
    tries = TRIES if tool == "rsync" and not stdin_list else 1
    if tries == 1:   # a copy that cannot resume is not run again after a cut
        route = None
    elif upload:
        route = (ssh, route[1], _far_file(args, ops, given))
    if not queue:
        return _retrying(argv, tries, route=route)
    slice_s = _setting(ENV_SLICE, SLICE_S)
    resource = SMALL_RESOURCE if small and mb <= small else RESOURCE   # a long copy never holds the small turn
    sliced = slice_s and tool == "rsync" and not stdin_list and "--no-partial" not in given   # else it could not resume
    who, sent_s = f"pid {os.getpid()} (ttp copy {tool}, {f'{mb:.0f}' if exact else f'over {cap:.0f}'} MB)", 0.0
    while True:   # one turn per pass: a copy that used up its slice gives the slot up and lines up again
        held = _wait_turn(who, resource, {"rate_kbps": rate, "sent_s": round(sent_s), "mb": round(mb, 1), "exact": exact})
        start = time.time()
        try:
            rc = _retrying(argv, tries, _slice_over(who, slice_s, resource) if sliced else None, route=route)
        finally:
            held.close()
            sent_s += time.time() - start
        if rc != YIELDED:
            return rc
