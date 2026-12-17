# SPDX-FileCopyrightText: © 2026 Tenstorrent USA, Inc.
# SPDX-License-Identifier: Apache-2.0
"""Checks that spill to other machines when this one's check slots are busy: `delivery.checks_spill_hosts`.

A project may list, in order, the ssh aliases of other machines its checks may run on. The account's
pool, `checks.spill_hosts` in the account settings (`ttp config --account checks.spill_hosts '["pool-a"]'`,
which a run never changes), follows that list in every project on this machine, so each spills
without a list of its own. No machines-list tag adds a host. The account's ban list, `checks.no_spill_hosts`
(`ttp config --account checks.no_spill_hosts '["host-x"]'`, ssh aliases or host names, which a run may only add
to), keeps a host out of every project's spill on this machine: an alias, its machine or ssh host, or the
machines list's `hostname` for it (full or short name) matches (banned), a project or pool list naming one is
refused at config time, and `ttp checks status` shows the list. `delivery.checks_spill_exclude` (ssh aliases or
host names, default none) keeps named hosts out of this project's routes, the pool and checks.spill_beside_device
included: an alias or the machines list's `hostname` for it matches (is_excluded), and the pick says it skipped them.
A box tagged `serving` in the machines list (`ttp machines tag <alias> serving`, set before its bring-up
to serve starts) is kept out the same way for every project (serving): matched as banned, and the pick says so.
A project's own empty list (`[]`)
keeps its checks here, the pool too; with neither, checks never leave this machine. A `ttp checks` run that may spill tries the listed hosts in
order before it takes a place here (`delivery.checks_spill_first`, default true: first), so this machine keeps
only the checks that cannot spill, and runs on the first that is allowed, reachable and has a free slot, as a
check with a check host does (remotecheck: a copy of exactly the commit, its output streamed back), with the
test workers that host's idle cores give it (workers: cores less the 1-minute load, never a fixed count). With
none, it queues here and, while it waits (its project's lane, a host-wide checks slot, the load guard,
test-worker slots), tries them again after each `delivery.checks_spill_after_s` (default SPILL_AFTER_S). With
checks_spill_first false it tries them only after that first wait. On a workstation (a laptop or desktop: netwait.workstation;
`delivery.checks_remote_only`, default auto, true or false overrides it) a heavy run whose spill hosts are all busy
waits for one, holding nothing here, rather than run here (remote_only): it falls back here only when none is busy,
every one out of reach or unusable, and then runs niced in this machine's few test slots. Light checks run here. The run says where it went, checks.json records it (`hosts`, `spilled_to`), and `ttp status`
and `ttp checks status` show it while it runs (status_lines).

Allowed: listed in one of those structured settings (the project's own list or the account's pool),
never by charter wording or a machines-list tag, and in the user's machines list (not retired, not tagged serving), and not
paused (a pause of its alias, or a fleet hold of the machine, or a pause of its alias or host name that any
of the user's projects here set, shared or not: paused_elsewhere), and its machine lock (`ttp lock <alias>`)
neither held nor reserved by anyone else. The run holds that lock while it runs, shared where the
resource allows it (several spilled checks share it; an exclusive holder or waiter keeps them off),
exclusively on a device lock. A host that is not allowed, whose lock is busy, that ssh does not reach,
that lacks git or tar, or whose slots are full is skipped, never a failure. So is a host where a device job
runs (device_busy, a lock-based safety gate, never a neighbour or site check): any of its device locks
(`<alias>-device`, the device names of its machines-list `shared` entry, the project's `device.locks` on it)
held, reserved or waited for, here or in the user's shared locks, or a running job row in the status of a
broker this project watches on it (a heal check with preset broker on that machine), or a process on it
that holds a Tenstorrent device node (DEVICE_NODES) open and is no check run of the pool (_device_holders,
in the host's probe: a device test that takes no lock). A broker whose status does not read within
BROKER_TIMEOUT_S, or reads no job rows, never keeps a run off: the locks alone decide. Nor does a holder scan
that cannot run or finish within DEVICE_SCAN_S: the run says so. The scan reads, without sudo, only what the
ssh user may (/proc/<pid>/fd of its own processes, and others' where the host lets it).
A project whose own rules let CPU-only checks run beside device jobs on a host lists it in
`checks.spill_beside_device` (ssh aliases, or "*" for every spill host; default none: beside_device): there
neither the device locks, the broker nor the holder scan keep a run off (its pause and machine lock still
do), and the run and its `ttp status` line say it runs beside a device job.
A machines-list entry tagged `cpu-beside-device` (`ttp machines tag <alias> cpu-beside-device`; default untagged: beside_machine)
says a device hold there does not exclude CPU work, for every project: the device gates above stand down as for
beside_device, and the run also takes no hold of the machine lock and does not wait on it (lock_busy), so it never delays
or waits behind a device holder; the pause and the load rule (checks.spill_load_near) still decide.
A project may also set its own pre-run hook, `checks.spill_pre_cmd` (a command; default none, so nothing
ships here: no neighbour, serving-state or site check): pick runs it here, read-only, before a run spills to a
host that passed the gates above, with the host as its last argument (pre_check). Exit 0: go; PRE_SKIP_RC (75):
skip the host for now; any other exit, a timeout or a hook that cannot run: an error, told, and the host is
skipped. It runs on hosts `checks.spill_beside_device` lists too, so there the project's hook decides about
device jobs. A machine with several hosts lists one of them as `alias:host` (target): the machine alias decides
whether it is allowed (machines list, charter or pool, pauses, its machine lock, which the run holds), the host
is what ssh reaches, what its own pause, lock and device checks name, and where the slots are claimed.
Runs already on the host go on. The skip shows in one line in `ttp status` and the web app (skip_lines)
while it is fresh (SKIP_SHOW_S). Its slots follow what it has idle now (checklane.host_slots): the runs
its idle cores (cores less the 1-minute load average) and available memory fit, at most the runs its
cores hold less the remote checks running there from any machine (their ttp-check.* folders a live process
works in once its run started, whose run script lives, or just made: _PROBE; a stalled copy's or a cut run's
leftover counts for none and is removed), not a
small fixed count; a host whose load does not read gets checklane.default_slots less those. This machine also holds one claim file
per slot it uses there (spill/<alias>.<n>.json in the checks slot folder), so its own runs never
take more. A claim whose remote ttp-check.* folder is not made yet (the few seconds of its copy) is
counted by neither, so the host can take one run more than its slots in that gap: a bound, not a guard.
A run's claim records the test workers it was granted there, and for checks.spill_hold_s (hold_s, default
90 s; less if the run ends first) they count as the host's load, which does not show them yet: each pick
checks the host's load again and sizes its workers under the host's reservation lock (<alias>.reserve there,
util.flocked), so runs of any project here starting at once each see the others' grants, and none starts on a
host whose load with them is at or above checks.spill_load_near (load_near, default 0.75) x its cores. Both
are account settings, as every project here shares the claims. A dead run's claim counts for nothing (holders).
A run's folder that no process uses and whose run script is gone (its host or link died before it could
clean up) does not count, and is removed once stale (_PROBE).
An entry of either list may be a table instead of an alias, `{"host": "<alias>", "max_runs": 1, "jobs": 16}`
(limits; all optional): max_runs caps this machine's checks running there at once (its claim files, which every
project here shares) below what its idle cores allow, and jobs gives each run there that many test workers
(the xdist -n its grant sets) instead of sizing them from the host's idle cores; a smaller box, or one whose
tests time out under load, gets a lower jobs. max_load (a positive number) is that host's own load line: no
check starts there while its 1-minute load, with this machine's runs just started, is above it; the lower of it
and checks.spill_load_near x its cores applies.
A host whose pinned checks env cannot be made (remotecheck's NO_ENV, as with no package index there) is
down for every project here (down_add): pick skips it, and `ttp status` says why (skip_lines), until a
run there passes its env step (down_clear) or, after DOWN_RETRY_S, the one run that tries it again.

Only a run whose every check may spill spills (check_spills): none with a host of its own (`host`,
delivery.checks_host; `"host": "local"` too unless the check says `"spill": true`), none that says
`"spill": false`, none run in the authoring worktree ("cwd": "authoring"), none behind checks.wrap_cmd
(the project's lock or queue wrapper, which may hold a device or a machine here) unless it has a remote
wrapper (the check's `spill_wrap_cmd`, else checks.spill_wrap_cmd: push.spill_wrap_of) or the project
says its wrappers need no device (`checks.wrap_needs_device: false`; unset or true: the need is unknown
or real, so it stays here: `ttp checks` and the queue-wait item say so and name both settings, wrap_note), and
never a light run (it never waits). On a spill host a check never runs
behind this machine's checks.wrap_cmd: it runs behind its remote wrapper when it has one (push.spill_to),
a wrapper missing there being a host fault (remotecheck), else unwrapped. A run that does not pass on a spill host runs again
(OFF_ENV): a spill host's own environment never fails a change, only a pass there counts, unless the tests gate proved
its failures new there (they pass on the base on that host: gatejudge.known_new), which fails it. The rerun waits for a slot here
as any run does and may spill to another listed host, never back to one its checks failed on (spill_off_add): a host fault
there (exit 75: the host paused, its lock or a tool gone mid-run) leaves that host one more try, once pick finds it free,
and a host its own fault kept off is tried again once the checks config changes (a new checks.spill_wrap_cmd) or
after FAULT_RETRY_S. Each bound of its wait here tries them all again, so a waiting run moves to the first that can take it.
With none left it runs here, whose result counts. Reruns are bounded (FAILS_FILE, kept across runs): an unchanged
head (same commit and check commands) never runs again on a spill host its checks failed on; a failure at import
(push.env_problem) reruns once per head on a spill host, then on this machine, whose result counts; and one where tests also failed for a reason
of their own (push.assertion_failures) is the change's failure at once, its missing package only a note.

A check that runs an agent CLI (AGENT_CLIS, the claude CLI among them, in command position after its
wrappers: needs_cli), which a spill host neither has nor is logged in to, never spills unless it says
`"spill": true`. Nor does one that reads commits with git (needs_history: `git diff --check <base>`, `git log`),
which the host's one-commit copy lacks. Such a check, and one with `"host": "local"`, does not keep the rest of its run here: the
run splits (stays_here). Its other checks go to the spill host and it runs on this machine in the same run,
whose one verdict needs every part to pass; a failure here counts at once (it never reruns elsewhere). Only
a check that is no test suite or build (checklane.run_class), unwrapped and in a clean checkout splits off
this way, as it runs here without a checks slot; any other check that may not spill keeps the whole run here,
where the normal admission (checks slot, load guard) covers it. So a spill host needs only what the
checks it gets run (git and tar, and python3 with the checks environment for pytest), never an agent CLI or
its sign-in.

A check whose command names a path of this machine (host_path: an absolute, `~` or `$HOME` path outside
the system folders, such as a project's own harness scripts) cannot run on a spill host, which
gets a copy of the commit only, so it never spills either; it splits off to run here the same way.
The harness's own check-plan step (needs_runtime: `ttp check-plan --purpose harness ...`) needs the
runtime installed here and the change's base env, which no spill host has, so it never spills either,
not even with `"spill": true`. It never splits off either: it runs its definition's commands (a test suite
among them) as subprocesses, which no cost class of the step itself covers, so the whole run stays here and
the normal admission (checks slot, load guard) covers the step and the suites beside it.
"""
from __future__ import annotations

import contextvars
import fcntl
import hashlib
import json
import math
import os
import re
import shlex
import stat
import subprocess
import time
import uuid
from pathlib import Path
from typing import Any

from . import remotecheck, util
from .liveness import not_dead as _alive   # the one rule, imported under the name callers use

KEY = "checks_spill_hosts"
EXCLUDE_KEY = "checks_spill_exclude"   # delivery.checks_spill_exclude: hosts the project keeps out of every route (is_excluded)
ACCOUNT_KEY = "checks.spill_hosts"   # the account's pool (project.ACCOUNT_KEYS), after a project's own list
NO_SPILL_KEY = "checks.no_spill_hosts"   # the account's ban list: hosts no project's checks spill to (banned)
BESIDE_KEY = "spill_beside_device"   # checks.spill_beside_device: hosts a device job keeps no spill off (beside_device)
BESIDE_TAG = "cpu-beside-device"   # machines-list tag: a device hold there excludes no CPU work (beside_machine)
NO_DEVICE_KEY = "wrap_needs_device"   # checks.wrap_needs_device false: a wrapped run needs no device and may spill
PRE_KEY = "spill_pre_cmd"   # checks.spill_pre_cmd: the project's own go/skip command before a spill to a host (pre_check)
PRE_TIMEOUT_S = 90   # the pre-run hook logs in over the same link as probe: as long as probe's widest window
ROUTE_FRESH_S = 420   # a failed ssh health check this recent keeps its host out of reach (route_down_why): past its re-probe wait (240 s at most) plus a tick and a probe
PRE_SKIP_RC = 75   # the pre-run hook's "not now": the host is skipped this time, no error
AFTER_KEY = "checks_spill_after_s"
INSTALL_KEY = "spill_install"   # checks.spill_install: a spill host may build the pinned checks env (install)
FIRST_KEY = "checks_spill_first"   # delivery.checks_spill_first: a spillable run tries the spill hosts before a place here (first)
REMOTE_ONLY_KEY = "checks_remote_only"   # delivery.checks_remote_only: on a workstation a busy pool is waited for (remote_only)
LOCAL_FALLBACK_KEY = "checks_local_fallback"   # delivery.checks_local_fallback: false = a spillable check never runs here (local_fallback)
MAX_LOAD_KEY = "checks_local_max_load"   # delivery.checks_local_max_load: above this 1-min load a spillable check waits (load_hold); unset: load_near() x cores
HELD_BACKOFF_MIN_S = 60.0   # a run held off this host looks for a spill host again after this, doubling (held_backoff_s)
HELD_BACKOFF_MAX_S = 600.0   # ... and at most this long between tries
REMOTE_ONLY_ENV = "TTP_TEST_REMOTE_ONLY"   # tests: "1"/"0" instead of this machine's kind when the setting is unset
SPILL_AFTER_S = 60.0
SPILL_WAIT_EVENT_S = 300.0   # a held project host with no spill host takes this long to tell the coordinator
OFF_ENV = "TTP_CHECKS_NO_SPILL"   # "1": these checks never spill; else the hosts a rerun keeps off (spill_off_add)
HOST_FAULT_TRIES = 2   # a spill host whose own fault (exit 75) ended a run this often is kept off its rerun
FAULT_RETRY_S = 600   # for this long, or until the checks config changes; then it is tried again
FAIL_VERDICT_HOSTS = 2   # on a workstation (remote_only), checks that failed on this many spill hosts failed: no rerun
HANG_VERDICT_HOSTS = 2   # one check command stopped by its silence limit on this many spill hosts hangs: no rerun
HANG = "hang."   # spill_off_add's mark of a host where a check command hung (hang_mark): kept off, as a failure
SLOW = "slow"   # spill_off_add's mark of a host whose tree copy timed out (remotecheck.COPY_TIMEOUT): kept off at once
BUSY = "busy"   # spill_off_add's mark of a host whose spill wrapper declined the run (a busy host): kept off at once
TESTS_MARK = "tests"   # spill_off_add's env-mark tail: the named tests' default command failed at import (testpick.named_run)
WRAP_ENV = "TTP_CHECKS_WRAP_REFUSED"   # this run's spill hosts whose wrapper refused it, each with why (wrap_refused)
WRAP_SAME_HOSTS = 3   # this many spill hosts (or every one listed) refusing a run for one reason: the wrapper's setting
ENV_FAULT_HOSTS = 2   # the checks failed at import this often on spill hosts: one fault of the spill env config
ENV_RETRY_S = 900   # after which (or once the checks config changes) a run tries the spill hosts again
TESTS_KEY = "checks.tests_cmd"   # the default tests command's replacement setting (testpick.TESTS_CMD)
FAILS_FILE = "checks-spill-fails.json"   # in the project state: where each head's checks failed on a spill host (fails)
FAILS_KEEP_S = 2 * 86400
YIELDS_FILE = "checks-spill-yields.jsonl"   # in the project state: each spill that gave way to a device job (yield_add)
GIVES_WAY = "the check gives way and reruns on another host"   # a yield's wording: remotecheck tells it from a host fault
YIELDS_MAX_BYTES = 64 * 1024
YIELDS_KEEP = 200   # lines kept once the file passes YIELDS_MAX_BYTES
FAULT_VOIDS_S = 3600   # a spill host's own fault (exit 75) voids the failures recorded there this recently (fail_void)
PROBE_TIMEOUT_S = 30
PROBE_TIMEOUT_TRIES = 3
PROBE_RETRY_DELAY_S = 3.0
PROBE_MIN_LEFT_S = 2.0   # less of a re-probe window left than this: not probed, never a failure of the host
PROBE_DEADLINE = contextvars.ContextVar("checks_spill_probe_deadline", default=None)
LOAD_NEAR = 0.75   # default checks.spill_load_near (load_near): no check starts on a spill host whose 1-minute load,
# with this machine's runs granted there and not yet in it, is this x its cores
LOAD_LAG_S = 90.0   # default checks.spill_hold_s (hold_s): a claim this recent may not show in its host's 1-minute
# load yet, so its granted workers count as load
BACKOFF_S, BACKOFF_MAX_S = 60.0, 900.0   # default checks.spill_backoff_s and _max_s (backoff_s): an unreachable host
#                                          is not probed again for this long, doubling per failure
DEVICE_SUFFIX = "-device"
DEVICE_WHY = "a device job runs there: "   # how a device-busy reason starts (device_busy, _device_holders)
BROKER_TIMEOUT_S = 10.0   # one read of a broker's status; past it the device locks alone decide
SPILL_MARK = {"checks_spill": True}   # in the label of a pool check run's hold of a host's lock (_take_hold)
BUSY_COOL_S = 300   # a host whose spill wrapper declined a run as busy (busy_add) is skipped this long
DOWN_RETRY_S = 1800   # a host marked down (down_add) takes one run again after this, which marks it again or clears it
SKIP_SHOW_S = 900   # a host skipped for a device job shows in `ttp status` and the web app this long after
_JOB_LISTS = ("jobs", "running_jobs", "active_jobs", "running")   # broker status: job rows (a list) or a count
_JOB_ONE = ("current_job", "active_job", "running_job")   # broker status: the one job under way
_RUNNING = {"running", "active", "started", "in_progress", "in-progress", "busy"}   # a `jobs` row's state that runs
AGENT_CLIS = ("claude", "codex", "cursor-agent")   # agent CLIs a spill host lacks: a check running one stays here
_SHELLS = ("sh", "bash", "dash", "zsh")   # needs_cli reads their -c script too
# Absolute paths every host has: a check naming only these may still spill (host_path).
_SYSTEM_DIRS = ("/usr/", "/bin/", "/sbin/", "/lib/", "/lib64/", "/lib32/", "/etc/", "/dev/", "/proc/", "/sys/")
RUNNING_MAX_AGE_MIN = 720   # a remote ttp-check.* folder older than this is a leftover, not a running check
FRESH_MIN = 5   # a folder of the ssh user this new is counted even with no process in it: a run's copy is under way
REAP_AFTER_MIN = 120   # a folder of the ssh user with no process in it, untouched this long, is removed
# The host's slots line: cores, available memory (KiB), running checks and the 1-minute load. A running check
# is a ttp-check.* folder of the temp folder some process of the ssh user works in (its /proc/<pid>/cwd,
# read with GNU find: a run's shell sits in its folder until the run ends) and whose run started (RUN_PID is there:
# a copy that stalled with a process in its folder is no running check), or one of the ssh user's made
# under FRESH_MIN ago, or one whose run script is still alive (its pid in remotecheck.RUN_PID; a run whose
# processes all work outside its folder): those are never removed. One of the ssh user's with none of these
# and older than REAP_AFTER_MIN is a run that died with its host or its link (no EXIT trap ran) and is
# removed. Another user's folder, whose processes cannot be read, and every folder on a host without /proc
# or GNU find, count while under RUNNING_MAX_AGE_MIN old. A removed run's temp root (remotecheck.scratch_dir) goes with it.
_PROBE = (remotecheck.RM_FN + "command -v git >/dev/null 2>&1 && command -v tar >/dev/null 2>&1 || exit 3\n"
          "c=$(nproc 2>/dev/null || getconf _NPROCESSORS_ONLN 2>/dev/null || echo 1)\n"
          "m=$(awk '/^MemAvailable:/{print $2}' /proc/meminfo 2>/dev/null)\n"
          "t=${TMPDIR:-/tmp}; t=${t%/}; r=$(cd \"$t\" 2>/dev/null && pwd -P)\n"
          "if [ -n \"$r\" ] && find /proc/self/cwd -maxdepth 0 -lname '/*' -printf '' >/dev/null 2>&1; then\n"
          "  u=$(id -u); n=0\n"
          "  live=\" $(find /proc/[0-9]*/cwd -maxdepth 0 -lname \"$r/ttp-check.*\" -printf '%l\\n' 2>/dev/null"
          " | awk -v p=\"$r/ttp-check.\" 'index($0, p) == 1 {s = substr($0, length(p) + 1); sub(/\\/.*/, \"\", s);"
          " print s}' | sort -u | tr '\\n' ' ')\"\n"
          "  for d in \"$t\"/ttp-check.*; do\n"
          "    [ -d \"$d\" ] || continue\n"
          "    if [ -z \"$(find \"$d\" -maxdepth 0 -user \"$u\" 2>/dev/null)\" ]; then\n"
          f"      [ -n \"$(find \"$d\" -maxdepth 0 -mmin -{RUNNING_MAX_AGE_MIN} 2>/dev/null)\" ] && n=$((n+1)); continue\n"
          "    fi\n"
          f"    p=$(head -c 20 \"$d/{remotecheck.RUN_PID}\" 2>/dev/null | tr -cd 0-9)\n"
          "    case \"$live\" in *\" ${d##*/ttp-check.} \"*) [ -n \"$p\" ] && { n=$((n+1)); continue; };; esac\n"
          "    if [ -n \"$p\" ] && kill -0 \"$p\" 2>/dev/null; then n=$((n+1)); continue; fi\n"
          f"    if [ -n \"$(find \"$d\" -maxdepth 0 -mmin -{FRESH_MIN} 2>/dev/null)\" ]; then n=$((n+1))\n"
          f"    elif [ -n \"$(find \"$d\" -maxdepth 0 -mmin +{REAP_AFTER_MIN} 2>/dev/null)\" ]; then _ttp_rm \"$d\" \"@RC@/ttp-rc-${{d##*/ttp-check.}}\"; fi\n"
          "  done\n"
          "else\n"
          "  n=$(find \"$t\" -maxdepth 1 -name 'ttp-check.*' -type d "
          f"-mmin -{RUNNING_MAX_AGE_MIN} 2>/dev/null | wc -l | tr -d ' ')\n"
          "fi\n"
          "l=$(cut -d' ' -f1 /proc/loadavg 2>/dev/null)\n"
          "echo \"ttp-spill $c ${m:-0} $n ${l:--}\"\n")
DEVICE_NODES = "/dev/tenstorrent*"   # a host's Tenstorrent device nodes (a glob); a process holding one open is a tenant
NODES_ENV = "TTP_TEST_DEVICE_NODES"   # tests: the device node glob instead of DEVICE_NODES
DEVICE_SCAN_S = 15   # the holder scan's share of PROBE_TIMEOUT_S; past it the scan is cut and fails open
DEVICE_HOLDERS_SHOWN = 3   # holders named in a skip reason; the rest are counted
# One line per holder process ("ttp-spill-dev <pid> <device> <command name>") but the pool's own check runs (their
# working folder, or the PWD they inherited, in a ttp-check.* folder of the host's temp folder: $2 as given, $3
# resolved), then "ttp-spill-dev-end". GNU find reads
# each /proc/<pid>/fd the ssh user may read; an unreadable one is skipped.
_SCAN = ("find /proc -maxdepth 0 -lname x -printf '' >/dev/null 2>&1 || { echo 'ttp-spill-dev-end nofind'; exit 0; }\n"
         "find /proc/[0-9]*/fd -maxdepth 1 -lname \"$1\" -printf '%h %l\\n' 2>/dev/null"
         " | awk '{split($1, a, \"/\"); if (!s[a[3]]++) print a[3], $2}' |\n"
         "while read -r p dev; do\n"
         "  case $(readlink /proc/$p/cwd 2>/dev/null) in \"$2\"/ttp-check.*|\"$3\"/ttp-check.*) continue;; esac\n"
         "  case $(tr '\\0' '\\n' </proc/$p/environ 2>/dev/null | sed -n 's/^PWD=//p') in\n"
         "    \"$2\"/ttp-check.*|\"$3\"/ttp-check.*) continue;; esac\n"
         "  echo \"ttp-spill-dev $p $dev $(head -c 40 /proc/$p/comm 2>/dev/null | tr -c 'A-Za-z0-9._+:\\n-' '_')\"\n"
         "done\n"
         "echo ttp-spill-dev-end\n")


def _slots_probe() -> str:
    """_PROBE, its stale run's temp root (remotecheck.scratch_dir) under the current remotecheck.SCRATCH_BASE."""
    return _PROBE.replace("@RC@", remotecheck.SCRATCH_BASE)


def _probe_script() -> str:
    """The host's probe: its slots line (_slots_probe), then the device holder scan (_SCAN, bounded by DEVICE_SCAN_S
    with `timeout`; none there: not run) when a DEVICE_NODES node exists, and the scan's exit code."""
    glob = os.environ.get(NODES_ENV) or DEVICE_NODES
    return (_slots_probe() + f"set -- {glob}\n"
            "t=${TMPDIR:-/tmp}; t=${t%/}\n"
            "if [ ! -e \"$1\" ]; then echo 'ttp-spill-dev-end none'\n"
            "elif ! command -v timeout >/dev/null 2>&1; then echo 'ttp-spill-dev-end notimeout'\n"
            f"else timeout -k 2 {DEVICE_SCAN_S} sh -c {shlex.quote(_SCAN)} _ {shlex.quote(glob)} \"$t\" \"$(cd \"$t\" 2>/dev/null && pwd -P)\" </dev/null; "
            "echo \"ttp-spill-dev-rc $?\"; fi\n")


def _device_holders(out: str) -> tuple[str, str]:
    """From a probe's output: (why the host is device-busy, "") when the scan names a holder, ("", why the scan
    did not read) when it was cut, could not run or printed no end line, else ("", "")."""
    held = re.findall(r"^ttp-spill-dev (\d+) (\S+) ?(.*)$", out, re.M)
    end = re.search(r"^ttp-spill-dev-end ?(\S*)$", out, re.M)
    rc = re.search(r"^ttp-spill-dev-rc (\d+)$", out, re.M)
    if held:
        named = ", ".join(f"pid {p} ({c or '?'}) holds {d}" for p, d, c in held[:DEVICE_HOLDERS_SHOWN])
        more = len(held) - DEVICE_HOLDERS_SHOWN
        return DEVICE_WHY + named + (f" and {more} more process(es)" if more > 0 else ""), ""
    if end and end.group(1) in ("", "none"):
        return "", ""
    if rc and rc.group(1) in ("124", "137"):
        return "", f"its device holder scan timed out after {DEVICE_SCAN_S} s"
    if end and end.group(1) == "nofind":
        return "", "its device holder scan cannot run (no GNU find there)"
    if end and end.group(1) == "notimeout":
        return "", "its device holder scan cannot run (no timeout command there)"
    return "", f"its device holder scan did not finish (exit {rc.group(1) if rc else 'unknown'})"


LIMIT_KEYS = ("max_runs", "jobs")   # a host entry's own whole-number limits (entries_of): runs at once, test workers per run
LOAD_LINE_KEY = "max_load"   # a host entry's own 1-minute load line (a number, not a count): _near's `line`
SSH_CONFIG_KEY = "ssh_config"   # a host entry's own ssh config file, for a host the account's ssh config cannot reach


def entries_of(v: Any, files: bool = True) -> list:
    """A `delivery.checks_spill_hosts` (or checks.spill_hosts) value set by `ttp config`, normalized: a list (or
    a JSON-encoded list) of ssh aliases, each either a string or a table `{"host": "<alias>", "max_runs": N,
    "jobs": N, "max_load": L, "ssh_config": "<path>"}` giving that host its own limits (all optional; positive
    integers, and a positive number for max_load) and the ssh config file every ssh to it reads (ssh_config_of;
    _config_file; `files` false, as on a read of the stored list: only a non-empty string, so a file gone bad since
    keeps only its own host out, untrusted_hosts). ValueError for
    anything else: a scalar or a table is refused, never read as one host; so is an unknown key in an entry."""
    if isinstance(v, str) and v.strip().startswith("["):
        try:
            v = json.loads(v)
        except ValueError:
            pass
    if not isinstance(v, (list, tuple)):
        raise ValueError(f"delivery.{KEY}: {v!r} is not a list of ssh aliases (e.g. [\"check-host-a\"]); "
                         "nothing was changed")
    out, bad, seen = [], [], set()
    for x in v:
        if isinstance(x, dict):
            alias = x.get("host").strip() if isinstance(x.get("host"), str) else x.get("host")
            extra = sorted(set(x) - {"host", *LIMIT_KEYS, LOAD_LINE_KEY, SSH_CONFIG_KEY})
            nums = [k for k in LIMIT_KEYS if k in x
                    and (isinstance(x[k], bool) or not isinstance(x[k], int) or x[k] < 1)]
            if LOAD_LINE_KEY in x:
                try:
                    if max_load_of(x[LOAD_LINE_KEY]) is None:
                        raise ValueError
                except ValueError:
                    nums.append(LOAD_LINE_KEY)
            if why := _host_problem(alias):
                bad.append(why)
            elif extra:
                bad.append(f"{alias!r}: unknown key(s) {', '.join(map(repr, extra))} (allowed: host, "
                           + ", ".join((*LIMIT_KEYS, LOAD_LINE_KEY, SSH_CONFIG_KEY)) + ")")
            elif SSH_CONFIG_KEY in x and not (_config_file(x[SSH_CONFIG_KEY]) if files
                                              else isinstance(x[SSH_CONFIG_KEY], str) and x[SSH_CONFIG_KEY].strip()):
                bad.append(f"{alias!r}: {SSH_CONFIG_KEY} {x[SSH_CONFIG_KEY]!r} is not an existing absolute file of this user "
                           "that only this user may write")
            elif nums:
                bad.append(f"{alias!r}: {', '.join(nums)} must be a positive number (a whole number but max_load)")
            entry = {"host": alias, **{k: x[k] for k in (*LIMIT_KEYS, SSH_CONFIG_KEY) if k in x}}
            if not bad and LOAD_LINE_KEY in x:
                entry[LOAD_LINE_KEY] = max_load_of(x[LOAD_LINE_KEY])
            entry = alias if len(entry) == 1 else entry
        else:
            alias = entry = x.strip() if isinstance(x, str) else x
            if why := _host_problem(alias):
                bad.append(why)
        if not bad and alias not in seen:
            seen.add(alias)
            out.append(entry)
    if bad:
        raise ValueError(f"delivery.{KEY}: " + "; ".join(bad) + "; nothing was changed")
    return out


def _config_file(path: Any) -> str:
    """`path` (a string, `~` expanded) when it is an absolute regular file this user owns and no group or other
    user may write (it is trusted like the account's own ssh config), else ""."""
    p = os.path.expanduser(path) if isinstance(path, str) else ""
    try:
        st = os.stat(p) if os.path.isabs(p) else None
    except OSError:
        return ""
    return p if st and stat.S_ISREG(st.st_mode) and st.st_uid == os.getuid() and not st.st_mode & 0o022 else ""


def hosts_of(v: Any) -> list[str]:
    """The ssh aliases of a spill-host list (entries_of), in order: the limits of a table entry left out."""
    return [e["host"] if isinstance(e, dict) else e for e in entries_of(v, files=False)]


def _config_entries(cfg: dict | None) -> list[dict]:
    """The table entries of the project's spill host list, then the account's pool, that name an ssh_config."""
    from . import project
    return [e for v in (((cfg or {}).get("delivery") or {}).get(KEY) or [],
                        (project.load_account_settings().get("checks") or {}).get("spill_hosts") or [])
            for e in _named_configs(v)]


def _named_configs(v: Any) -> list[dict]:
    """The table entries of spill host list `v` that name an ssh_config; none for a list entries_of refuses."""
    try:
        return [e for e in entries_of(v, files=False) if isinstance(e, dict) and e.get(SSH_CONFIG_KEY)]
    except ValueError:
        return []


def untrusted_hosts(cfg: dict | None) -> list[str]:
    """The listed spill hosts whose entry names an ssh_config that is no longer an absolute file only this user
    may write (moved, removed or loosened since it was set): left out of every route until it is fixed, never
    reached without that file."""
    return list(dict.fromkeys(e["host"] for e in _config_entries(cfg) if not _config_file(e[SSH_CONFIG_KEY])))


def config_paths(cfg: dict | None) -> list[str]:
    """Every ssh_config file a listed spill host's entry names (`~` expanded): pathguard protects them, since
    each runs on every ssh to its host."""
    return list(dict.fromkeys(os.path.expanduser(str(e[SSH_CONFIG_KEY])) for e in _config_entries(cfg)))


def _entry(cfg: dict | None, alias: str) -> dict:
    """The first table entry naming `alias` in the project's spill list, else the account's pool; {} for a plain
    alias or a malformed list."""
    from . import project
    lists = [((cfg or {}).get("delivery") or {}).get(KEY) or [],
             (project.load_account_settings().get("checks") or {}).get("spill_hosts") or []]
    for v in lists:
        try:
            for e in entries_of(v, files=False):
                if isinstance(e, dict) and e["host"] == alias:
                    return e
                if e == alias:
                    return {}
        except ValueError:
            continue
    return {}


def limits(cfg: dict | None, alias: str) -> dict:
    """A spill host's own limits, `{"max_runs": N, "jobs": N, "max_load": L}` or part of it, from its entry (_entry);
    {} for a plain alias. max_runs: this machine's checks running there at once, at most (pick: its claims, which
    every project here shares); jobs: a run's test workers there, instead of the host's idle cores (workers);
    max_load: its load line (_near)."""
    e = _entry(cfg, alias)
    return {k: e[k] for k in (*LIMIT_KEYS, LOAD_LINE_KEY) if k in e}


def ssh_config_of(cfg: dict | None, alias: str) -> str:
    """The ssh config file spill host `alias`'s entry names (`~` expanded), else "": remotecheck._ssh reads it
    with -F for every ssh to that host. Named but gone bad since (untrusted_hosts): still that path, so
    remotecheck._config_args sees it and makes that ssh fail rather than reach the host without it."""
    named = _entry(cfg, alias).get(SSH_CONFIG_KEY)
    return os.path.expanduser(named) if isinstance(named, str) and named.strip() else ""


def config_pairs(v: Any) -> set[tuple[str, str]]:
    """The (host, ssh_config) pairs of spill host list `v`'s entries that name a config file; empty for a list
    entries_of refuses."""
    return {(e["host"], str(e[SSH_CONFIG_KEY])) for e in _named_configs(v)}


WINDOW_KEYS = ("host", "from", "until", "why")


def _when(x: Any, label: str) -> float:
    """An ISO time with its offset (`2026-03-01T09:00:00-08:00`, or `Z`) as epoch seconds; ValueError otherwise."""
    from datetime import datetime
    try:
        d = datetime.fromisoformat(str(x).strip().replace("Z", "+00:00"))
    except ValueError:
        raise ValueError(f"{label} {x!r} is not an ISO time") from None
    if d.tzinfo is None:
        raise ValueError(f"{label} {x!r} has no offset (e.g. 2026-03-01T09:00:00-08:00 or ...Z)")
    return d.timestamp()


def window_of(e: Any) -> tuple[str, float, float, str]:
    """A checks_spill_exclude entry as (host, from, until, why): a plain alias holds always (from 0, until inf).
    ValueError for a malformed windowed entry."""
    if not isinstance(e, dict):
        return str(e), 0.0, math.inf, ""
    if extra := sorted(set(e) - set(WINDOW_KEYS)):
        raise ValueError(f"window entry {e!r} has unknown keys {extra} (allowed: {', '.join(WINDOW_KEYS)})")
    if "until" not in e or not str(e.get("why") or "").strip():
        raise ValueError(f"window entry {e!r} needs an until time and a why (a citation of the order)")
    start = _when(e["from"], "from") if e.get("from") not in (None, "") else 0.0
    end = _when(e["until"], "until")
    if end <= start:
        raise ValueError(f"window entry {e!r}: until is not after from")
    return str(e.get("host") or "").strip(), start, end, str(e["why"]).strip()


def excludes_of(v: Any) -> list[str | dict]:
    """A `delivery.checks_spill_exclude` value set by `ttp config`: a list (or a JSON-encoded list) of ssh aliases
    or host names, or windowed entries `{"host": alias, "from": ISO time (optional), "until": ISO time, "why": cite}`
    that count only from `from` until `until` (_excludes; drop_expired removes one once it has ended).
    ValueError for anything else, and nothing is changed."""
    if isinstance(v, str) and v.strip().startswith("["):
        try:
            v = json.loads(v)
        except ValueError:
            pass
    if not isinstance(v, (list, tuple)):
        raise ValueError(f"delivery.{EXCLUDE_KEY}: {v!r} is not a list of ssh aliases or host names "
                         "(e.g. [\"check-host-a\"]); nothing was changed")
    out, bad = [], []
    for x in v:
        x = str(x).strip() if isinstance(x, str) else x
        if isinstance(x, dict):
            try:
                host = window_of(x)[0]
            except ValueError as e:
                bad.append(str(e))
                continue
            x = {k: str(x[k]).strip() for k in WINDOW_KEYS if x.get(k) not in (None, "")}
            x["host"] = host
        if why := remotecheck.host_problem(x["host"] if isinstance(x, dict) else x):
            bad.append(why)
        out.append(x)
    if bad:
        raise ValueError(f"delivery.{EXCLUDE_KEY}: " + "; ".join(bad) + "; nothing was changed")
    return list({json.dumps(x, sort_keys=True): x for x in out}.values())


def _excludes(cfg: dict | None, now: float | None = None) -> set[str]:
    """The project's delivery.checks_spill_exclude hosts in force at `now` (default: now), lower-cased: a plain
    alias always, a windowed entry only from its `from` until its `until`; empty when unset or malformed
    (problems names it)."""
    now = time.time() if now is None else now
    try:
        got = excludes_of(((cfg or {}).get("delivery") or {}).get(EXCLUDE_KEY) or [])
    except ValueError:
        return set()
    return {h.lower() for h, a, b, _ in map(window_of, got) if a <= now < b}


def drop_expired(p, now: float | None = None) -> list[str]:
    """Model-free, each daemon tick: the windowed entries of delivery.checks_spill_exclude whose `until` has passed
    are dropped from the setting (a harness change the config log records once, and the review lists: the
    entries with their windows). Returns their hosts; [] when none ended or the setting is malformed."""
    from . import configwho
    now = time.time() if now is None else now
    try:
        got = excludes_of(((p.raw_config().get("delivery") or {}).get(EXCLUDE_KEY)) or [])
    except ValueError:
        return []
    gone = [e for e in got if isinstance(e, dict) and window_of(e)[2] <= now]
    if gone:
        p.set_config(f"delivery.{EXCLUDE_KEY}", [e for e in got if e not in gone],
                     by=configwho.by("harness", via="exclude window ended"))
    return [e["host"] for e in gone]


def is_excluded(cfg: dict | None, alias: str, known: dict | None = None, now: float | None = None) -> bool:
    """Whether delivery.checks_spill_exclude keeps spill host `alias` out at `now`: it names the alias, its machine or
    ssh host (target), or the machines list's `hostname` for either (full or short name), inside its window."""
    out = _excludes(cfg, now)
    if not out:
        return False
    from . import machines
    known = machines.load() if known is None else known
    machine, host = target(alias, known)
    names = {alias, machine, host}
    for n in (machine, host):
        if h := str((known.get(n) or {}).get("hostname") or "").strip():
            names |= {h, h.split(".")[0]}
    return bool({n.lower() for n in names} & out)


def excluded_hosts(cfg: dict | None) -> list[str]:
    """The listed spill hosts (the project's own, then the pool) that delivery.checks_spill_exclude keeps out."""
    if not _excludes(cfg):
        return []
    from . import machines
    known = machines.load()
    return [h for h in _listed_hosts(cfg) if is_excluded(cfg, h, known)]


def exclude_lines(cfg: dict | None) -> list[str]:
    """`ttp checks status` line: the listed spill hosts delivery.checks_spill_exclude keeps out."""
    got = excluded_hosts(cfg)
    try:
        wins = [window_of(e) for e in excludes_of(((cfg or {}).get("delivery") or {}).get(EXCLUDE_KEY) or [])]
        always = {h.lower() for h, _, b, _ in wins if not math.isfinite(b)}   # a plain entry holds it whatever a window says
        ends = {h.lower(): b for h, _, b, _ in wins if math.isfinite(b) and h.lower() not in always}
    except ValueError:
        ends = {}
    from datetime import datetime, timezone
    shown = [f"{h} (until {datetime.fromtimestamp(ends[h.lower()], timezone.utc):%Y-%m-%d %H:%M} UTC)" if h.lower() in ends else h
             for h in got]
    return [f"spill hosts excluded by the project (delivery.{EXCLUDE_KEY}): {', '.join(shown)}"] if got else []


def _host_problem(x: Any) -> str:
    if x == remotecheck.LOCAL:
        return f"{x!r} is this machine, not a host to spill to"
    return remotecheck.host_problem(x)


def problems(delivery: dict) -> list[str]:
    """Config check of the spill settings."""
    out = []
    v = (delivery or {}).get(KEY)
    if v is not None:
        try:
            hosts_of(v)
        except ValueError as e:
            out.append(str(e).replace("; nothing was changed", ""))
        if bad := banned_in(v):
            out.append(f"delivery.{KEY}: {', '.join(bad)} is banned by the account's {NO_SPILL_KEY}; "
                       "its checks never spill there")
    if (x := (delivery or {}).get(EXCLUDE_KEY)) is not None:
        try:
            excludes_of(x)
        except ValueError as e:
            out.append(str(e).replace("; nothing was changed", ""))
    a = (delivery or {}).get(AFTER_KEY)
    if a is not None and (isinstance(a, bool) or not isinstance(a, (int, float)) or a < 0):
        out.append(f"delivery.{AFTER_KEY}: {a!r} is not a number of seconds")
    if (f := (delivery or {}).get(FIRST_KEY)) is not None:
        try:
            first_of(f)
        except ValueError as e:
            out.append(str(e).replace("; nothing was changed", ""))
    try:
        remote_only_of((delivery or {}).get(REMOTE_ONLY_KEY))
    except ValueError as e:
        out.append(str(e).replace("; nothing was changed", ""))
    if (f := (delivery or {}).get(LOCAL_FALLBACK_KEY)) is not None:
        try:
            local_fallback_of(f)
        except ValueError as e:
            out.append(str(e).replace("; nothing was changed", ""))
    return out


def no_spill_of(v: Any) -> list[str]:
    """A `checks.no_spill_hosts` value set by `ttp config --account`: a list (or a JSON-encoded list) of ssh
    aliases or host names. ValueError for anything else."""
    try:
        return hosts_of(v)
    except ValueError as e:
        raise ValueError(str(e).replace(f"delivery.{KEY}", NO_SPILL_KEY)) from None


def _name_forms(x: str) -> set[str]:
    """A host name and its short form (first label), lower-cased; an address keeps no short form."""
    x = str(x).strip().lower()
    short = x.split(".")[0]
    return set() if not x else {x} if short.isdigit() else {x, short}


def no_spill() -> list[str]:
    """The account's ban list (checks.no_spill_hosts) in order; [] when unset or malformed."""
    from . import project
    try:
        return no_spill_of((project.load_account_settings().get("checks") or {}).get("no_spill_hosts") or [])
    except ValueError:
        return []


def banned(alias: str, known: dict | None = None, ban: list[str] | None = None) -> str:
    """The checks.no_spill_hosts entry that keeps spill host `alias` out, else "": it names the alias, its
    machine or ssh host (target), or the machines list's `hostname` for either, by full or short name."""
    ban = no_spill() if ban is None else ban
    if not ban:
        return ""
    from . import machines
    known = machines.load() if known is None else known
    machine, host = target(alias, known)
    names = set().union(*(_name_forms(n) for n in (alias, machine, host)))
    for n in (machine, host):
        names |= _name_forms((known.get(n) or {}).get("hostname") or "")
    return next((b for b in ban if _name_forms(b) & names), "")


def banned_in(v: Any, known: dict | None = None) -> list[str]:
    """The hosts of spill list `v` (a project's delivery.checks_spill_hosts or the account's pool) that
    checks.no_spill_hosts bans; [] when none is or `v` is malformed."""
    try:
        got = hosts_of(v)
    except ValueError:
        return []
    ban = no_spill()
    return [h for h in got if banned(h, known, ban)] if ban else []


def ban_refusal(key: str, v: Any) -> str:
    """Why setting spill list `key` to `v` is refused: it names a host checks.no_spill_hosts bans; else ""."""
    if bad := banned_in(v):
        return (f"{key}: {', '.join(bad)} is banned from every project's checks by the account's "
                f"{NO_SPILL_KEY} ({json.dumps(no_spill())}); nothing was changed")
    return ""


def serving(alias: str, known: dict | None = None) -> str:
    """The machines-list name tagged serving (alerts.serving_machine: a box that serves, or is being brought up
    to) that spill host `alias` names, else "": matched as banned() matches checks.no_spill_hosts."""
    from . import alerts, machines
    known = machines.load() if known is None else known
    tagged = [n for n, m in known.items() if alerts.serving_machine(m)]
    return banned(alias, known, [x for n in tagged for x in (n, known[n].get("hostname")) if x])


def _raw_listed(cfg: dict | None) -> list[str]:
    """The project's spill list then the account's pool, before any ban; [] when its own list is empty or
    malformed."""
    own = ((cfg or {}).get("delivery") or {}).get(KEY)
    try:
        mine = hosts_of(own) if own is not None else []
    except ValueError:
        return []
    if own is not None and not mine:
        return []
    return list(dict.fromkeys([*mine, *account_hosts()]))


def banned_listed(cfg: dict | None) -> list[str]:
    """The hosts in the project's spill list or the account's pool that checks.no_spill_hosts keeps out."""
    return banned_in(_raw_listed(cfg)) if no_spill() else []


def serving_listed(cfg: dict | None) -> list[str]:
    """The hosts in the project's spill list or the account's pool tagged serving in the machines list (those
    checks.no_spill_hosts bans are named there instead)."""
    from . import machines
    known, ban = machines.load(), no_spill()
    return [h for h in _raw_listed(cfg) if not (ban and banned(h, known, ban)) and serving(h, known)]


def settable_hosts(v: Any) -> list:
    """entries_of(v) for a config_set of delivery.checks_spill_hosts (aliases and tables with limits); ValueError
    also when it names a host the account's checks.no_spill_hosts bans."""
    got = entries_of(v)
    if why := ban_refusal(f"delivery.{KEY}", [e["host"] if isinstance(e, dict) else e for e in got]):
        raise ValueError(why)
    return got


def no_spill_lines(cfg: dict | None = None) -> list[str]:
    """`ttp checks status` lines: the account's ban list, then the listed hosts tagged serving or whose ssh config
    went bad."""
    return ([f"spill hosts banned for every project ({NO_SPILL_KEY}): {', '.join(b)}"] if (b := no_spill()) else []) + \
        ([f"spill hosts skipped (tagged serving in the machines list): {', '.join(t)}"] if (t := serving_listed(cfg)) else []) + \
        ([f"spill hosts skipped (their {SSH_CONFIG_KEY} is no longer an absolute file only this user may write): "
          f"{', '.join(u)}"] if (u := untrusted_hosts(cfg)) else [])


def account_hosts() -> list[str]:
    """The account's pool (checks.spill_hosts in the account settings) in order; [] when unset or malformed."""
    from . import project
    try:
        return hosts_of((project.load_account_settings().get("checks") or {}).get("spill_hosts") or [])
    except ValueError:
        return []


def hosts(cfg: dict | None) -> list[str]:
    """The project's spill hosts in order, then the account's pool, less those checks.no_spill_hosts bans and
    those delivery.checks_spill_exclude keeps out (is_excluded); [] when the project's own list is empty (it keeps
    its checks here) or malformed (config_problems names it)."""
    listed = _listed_hosts(cfg)
    if not listed or not _excludes(cfg):
        return listed
    from . import machines
    known = machines.load()
    return [h for h in listed if not is_excluded(cfg, h, known)]


def _listed_hosts(cfg: dict | None) -> list[str]:
    """The hosts before delivery.checks_spill_exclude: hosts()."""
    if not (listed := _raw_listed(cfg)):
        return []
    from . import machines
    known, ban = machines.load(), no_spill()
    bad = untrusted_hosts(cfg)
    return [h for h in listed if not (ban and banned(h, known, ban)) and not serving(h, known) and h not in bad]


def off_list(project_dir: str, alias: str) -> str:
    """Why spill host `alias` may no longer take a check of the project at `project_dir`, or "": hosts() of
    its settings as they are now no longer lists it (taken off its list or the account's pool, or banned).
    A folder that is no project, or settings that cannot be read, say nothing (the pick checked them)."""
    if (cfg := config_of(project_dir)) is None:
        return ""
    listed = hosts(cfg)
    if alias in listed:
        return ""
    try:   # a host of a listed machine (machine:host) is listed with it, as allowed() reads it; the run
        from . import machines   # names a listed `machine:host` entry by its ssh host (remotecheck --host)
        known = machines.load()
        if target(alias, known)[0] in listed or any(target(h, known)[1] == alias for h in listed):
            return ""
    except Exception:
        return ""
    return (f"{alias} is no longer one of the project's spill hosts (delivery.{KEY}, the account's pool, less "
            f"{NO_SPILL_KEY} and boxes tagged serving); no check starts there")


def yield_taker(project_dir: str, alias: str) -> dict:
    """The device job a check spilled to `alias` must give way to now (see yield_why), as {lock, label, project,
    waited_s} (locks.ticket_info, or the reservation's holder); {} when none. A folder that is no project, or a
    lock that cannot be read, says nothing."""
    from . import locks, machines, shared
    from .project import Project
    if not holds_late(cfg := config_of(project_dir), alias):
        return {}
    try:
        known = machines.load()
        p = Project(project_dir)
        for res in device_locks_of(cfg, alias, known):
            for d in dict.fromkeys([shared.locks_dir(p, res, cfg), shared.root() / res]):
                if r := locks.reservation(locks.reserve_path(d, res)):
                    return {"lock": res, "label": r["holder"], "project": "", "waited_s": r["waited_s"]}
                if t := next(iter(locks.queued(d, res)), None):
                    return {"lock": res, **locks.ticket_info(t)}
    except Exception:
        return {}
    return {}


def yield_why(project_dir: str, alias: str, log: bool = False) -> str:
    """Why a check spilled to `alias` must give way now, or "": its machine is tagged `device` (not BESIDE_TAG,
    not checks.spill_beside_device) and a device lock of it has a taker queued (shared or exclusive: the
    check holds the lock exclusively, so both wait for it) or a reservation, here or in the user's shared locks. The check's own hold is no reason. `log`: the check has not started, so the
    yield is recorded here (yield_add, no run seconds); a running one is recorded when its lock is free."""
    if not (t := yield_taker(project_dir, alias)):
        return ""
    if log:
        yield_add(project_dir, alias, t, 0)
    return f"a device job is waiting for {t['lock']} on {alias}; {GIVES_WAY}"


def yield_add(project_dir: str, alias: str, taker: dict, free_s: float) -> None:
    """Append to YIELDS_FILE the spill of this run that gave way on `alias` to device job `taker` (yield_taker),
    `free_s` seconds before its lock was free: time, box, this run's project, task and run, the job's project and
    label and the seconds it had waited. Trimmed to its last YIELDS_KEEP lines past YIELDS_MAX_BYTES. A record is
    proof only: never a reason for the checks run to fail."""
    from . import locks, project
    ids = locks.run_ids()
    rec = {"ts": time.time(), "box": alias, "project": ids.get("project", ""), "task": ids.get("task_id", ""),
           "run": ids.get("run_id", ""), "waiter_project": taker.get("project", ""),
           "waiter_label": taker.get("label", ""), "waited_s": taker.get("waited_s", 0), "free_s": round(free_s, 1)}
    try:
        path = project.Project(project_dir).state / YIELDS_FILE
        with open(path.with_name(path.name + ".lock"), "a") as lk:
            fcntl.flock(lk, fcntl.LOCK_EX)
            if path.exists() and path.stat().st_size > YIELDS_MAX_BYTES:
                project.durable_write(path, "".join(f"{x}\n" for x in path.read_text().splitlines()[-YIELDS_KEEP:]))
            project.durable_append(path, json.dumps(rec) + "\n")
    except (OSError, ValueError):
        pass


def yield_held(project_dir: str, alias: str) -> None:
    """Record the yield of a check that found a device job holding `alias`'s lock when its suite was to start
    (yield_add, no run seconds), the job named by its queued ticket or else by the lock's holder; nothing when no
    device job is the reason (box_run_hold also gives up waiting for another spill's run)."""
    from .project import Project
    if why := device_busy(Project(project_dir), config_of(project_dir), alias):
        yield_add(project_dir, alias, yield_taker(project_dir, alias) or {"label": why.split(": ", 1)[-1]}, 0)


def holds_late(cfg: dict | None, alias: str) -> bool:
    """Whether a check spilled to `alias` takes its machine lock only for its suite's run there (box_run_hold),
    not at pick: the machine is tagged `device` (not BESIDE_TAG, not checks.spill_beside_device)."""
    from . import machines
    return cfg is not None and not beside_device(cfg, alias) and _device_tagged(machines.load(), alias)


HOLD_WAIT_S = 600   # box_run_hold waits this long for another spill's run on the box to end
HOLD_POLL_S = 5   # and polls this often


def box_run_hold(project_dir: str, alias: str, what: str = "") -> tuple[bool, Any]:
    """The hold of device-tagged `alias`'s machine lock for the suite's run there only, not while it waits for
    a slot, builds its env or copies files: (True, lock) once taken, (True, None) where none is needed, and
    (False, None) when a device job holds it now. Another spill's run holding it is waited for (HOLD_WAIT_S),
    never a host fault. The caller closes the lock the moment the run ends."""
    from .project import Project
    from . import machines
    if not holds_late(cfg := config_of(project_dir), alias):
        return True, None
    p, end = Project(project_dir), time.time() + HOLD_WAIT_S
    while (lock := _take_hold(p, cfg, target(alias, machines.load())[0], what)) is None:
        if device_busy(p, cfg, alias) or time.time() > end:
            return False, None
        time.sleep(HOLD_POLL_S)
    return True, lock


def _own_hosts(cfg: dict | None) -> list[str]:
    try:
        return hosts_of(((cfg or {}).get("delivery") or {}).get(KEY) or [])
    except ValueError:
        return []


def _source(cfg: dict | None, alias: str) -> str:
    """Which setting lists `alias`: the project's own list, else the account's pool."""
    if alias in _own_hosts(cfg):
        return f"delivery.{KEY}"
    return f"{ACCOUNT_KEY}, the account's pool"


def wrapped_ok(cfg: dict | None) -> bool:
    """Whether the project says the commands behind its wrappers need no device (checks.wrap_needs_device
    false); unset, true or anything else: unknown, so a wrapped run stays here."""
    checks = (cfg or {}).get("checks")
    return isinstance(checks, dict) and checks.get(NO_DEVICE_KEY) is False


def beside_of(v: Any) -> str | list[str]:
    """A `checks.spill_beside_device` value set by `ttp config`: "*" (every spill host) or a list (or a
    JSON-encoded list) of ssh aliases; a list naming "*" is "*". ValueError for anything else."""
    if isinstance(v, str) and v.strip() == "*":
        return "*"
    if isinstance(v, str) and v.strip().startswith("["):
        try:
            v = json.loads(v)
        except ValueError:
            pass
    if not isinstance(v, (list, tuple)):
        raise ValueError(f"checks.{BESIDE_KEY}: {v!r} is not a list of ssh aliases (e.g. [\"check-host-a\"]) "
                         "or \"*\"; nothing was changed")
    out = [str(x).strip() if isinstance(x, str) else x for x in v]
    if "*" in out:
        return "*"
    if bad := [why for x in out if (why := remotecheck.host_problem(x))]:
        raise ValueError(f"checks.{BESIDE_KEY}: " + "; ".join(bad) + "; nothing was changed")
    return list(dict.fromkeys(out))


def beside_device(cfg: dict | None, alias: str) -> bool:
    """Whether the project lets its checks spill to `alias` while a device job runs there
    (checks.spill_beside_device names it, or is "*"); unset or malformed: no."""
    checks = (cfg or {}).get("checks")
    v = checks.get(BESIDE_KEY) if isinstance(checks, dict) else None
    try:
        got = beside_of(v) if v is not None else []
    except ValueError:
        return False
    return got == "*" or alias in got or target(alias)[1] in got


def beside_machine(alias: str) -> bool:
    """Whether the machines list tags spill host `alias`'s machine or host BESIDE_TAG: device holds keep no CPU run off."""
    from . import machines
    known = machines.load()
    return any(BESIDE_TAG in machines._tags_of(known.get(n) or {}) for n in dict.fromkeys(target(alias, known)))


def pre_cmd_of(v: Any) -> tuple[str, ...]:
    """A `checks.spill_pre_cmd` value as argv words; () when unset or empty. ValueError when it is not a
    string or does not parse."""
    from . import push
    return push._argv_words(v, f"checks.{PRE_KEY}")


def pre_check(p, cfg: dict | None, alias: str) -> str:
    """"" when the project's own pre-run hook (checks.spill_pre_cmd; none set: always "") lets a run spill to
    `alias`, else why not. The hook runs here, in the project's folder, with the host as its last argument and
    TTP_SPILL_HOST, TTP_SPILL_MACHINE and TTP_PROJECT set; it must only read. Exit 0: go; PRE_SKIP_RC: not now;
    any other exit, a timeout (PRE_TIMEOUT_S) or a hook that cannot run is an error, and the host is skipped."""
    checks = (cfg or {}).get("checks")
    try:
        words = pre_cmd_of(checks.get(PRE_KEY) if isinstance(checks, dict) else None)
    except ValueError as e:
        return f"its pre-run hook error: {e}"
    if not words:
        return ""
    machine, host = target(alias)
    env = {**os.environ, "TTP_SPILL_HOST": host, "TTP_SPILL_MACHINE": machine, "TTP_PROJECT": str(p.base)}
    try:
        r = subprocess.run([*words, host], cwd=str(p.root), env=env, stdin=subprocess.DEVNULL, capture_output=True,
                           text=True, timeout=PRE_TIMEOUT_S)
    except subprocess.TimeoutExpired:
        return f"its pre-run hook error: checks.{PRE_KEY} timed out after {PRE_TIMEOUT_S} s"
    except OSError as e:
        return f"its pre-run hook error: checks.{PRE_KEY} cannot run: {e}"
    said = (r.stdout or "").strip() or (r.stderr or "").strip()
    said = f": {said}" if said else ""
    if r.returncode == 0:
        return ""
    if r.returncode == PRE_SKIP_RC:
        return f"its pre-run hook says not now (checks.{PRE_KEY}){said}"
    return f"its pre-run hook error: checks.{PRE_KEY} exited {r.returncode}{said}"


WRAP_NOTE = (f"checks behind checks.wrap_cmd never spill while neither checks.spill_wrap_cmd (their wrapper on a "
             f"spill host) is set nor checks.{NO_DEVICE_KEY} is false (the wrapper needs no device); set one to let "
             "them spill")


def wrap_note(cfg: dict | None) -> str:
    """WRAP_NOTE when the project's checks.wrap_cmd keeps the commands behind it here (no spill wrapper, and
    wrapped_ok not set), else ""."""
    from . import push
    try:
        if not push.wrap_of(cfg) or push.spill_wrap_of(None, cfg) or wrapped_ok(cfg):
            return ""
    except ValueError:
        return ""
    return WRAP_NOTE


def wrap_keeps_here(cmds: list, cfg: dict | None) -> str:
    """WRAP_NOTE when a check of `cmds` stays here only because it runs behind checks.wrap_cmd (check_spills
    with wrapped_ok would let it go), else ""."""
    checks = (cfg or {}).get("checks")
    ok = {**(cfg or {}), "checks": {**(checks if isinstance(checks, dict) else {}), NO_DEVICE_KEY: False}}
    return WRAP_NOTE if any(getattr(c, "wrap", ()) and not check_spills(c, cfg) and check_spills(c, ok)
                            for c in cmds) else ""


def wrap_problems(checks: Any) -> list[str]:
    """Config check of checks.wrap_needs_device, checks.spill_wrap_cmd, checks.spill_beside_device,
    checks.spill_pre_cmd and checks.spill_install."""
    from . import push
    v = checks.get(NO_DEVICE_KEY) if isinstance(checks, dict) else None
    out = [] if v is None or isinstance(v, bool) else [f"checks.{NO_DEVICE_KEY}: {v!r} is not true or false"]
    for key, of in ((BESIDE_KEY, beside_of), (INSTALL_KEY, install_of)):
        if (b := checks.get(key) if isinstance(checks, dict) else None) is not None:
            try:
                of(b)
            except ValueError as e:
                out.append(str(e).replace("; nothing was changed", ""))
    try:
        pre_cmd_of(checks.get(PRE_KEY) if isinstance(checks, dict) else None)
    except ValueError as e:
        out.append(str(e))
    try:
        push.spill_wrap_of(None, {"checks": checks})
    except ValueError as e:
        out.append(str(e))
    return out


def after_of(v: Any) -> float:
    """A `delivery.checks_spill_after_s` value set by `ttp config`: seconds, at least 0."""
    try:
        n = float(v)
    except (TypeError, ValueError):
        n = -1.0
    if isinstance(v, bool) or not n >= 0:
        raise ValueError(f"delivery.{AFTER_KEY}: {v!r} is not a number of seconds; nothing was changed")
    return n


def after_s(cfg: dict | None) -> float:
    """How long a run waits here before it tries the spill hosts."""
    v = ((cfg or {}).get("delivery") or {}).get(AFTER_KEY)
    return float(v) if isinstance(v, (int, float)) and not isinstance(v, bool) and v >= 0 else SPILL_AFTER_S


def spill_wait_event_s(cfg: dict | None) -> float:
    """Seconds a held project host with no spill host waits before one event; 0 disables it."""
    from . import checklane
    return checklane._seconds(cfg, "spill_wait_event_s", SPILL_WAIT_EVENT_S)


def first_of(v: Any) -> bool:
    """A `delivery.checks_spill_first` value set by `ttp config`: true or false."""
    if isinstance(v, bool):
        return v
    t = str(v).strip().lower()
    if t in ("1", "true", "yes", "on"):
        return True
    if t in ("0", "false", "no", "off"):
        return False
    raise ValueError(f"delivery.{FIRST_KEY}: {v!r} is not true or false; nothing was changed")


def local_fallback_of(v: Any) -> bool:
    """A `delivery.checks_local_fallback` value set by `ttp config`: true or false."""
    try:
        return first_of(v)
    except ValueError:
        raise ValueError(f"delivery.{LOCAL_FALLBACK_KEY}: {v!r} is not true or false; nothing was changed") from None


def local_fallback(cfg: dict | None) -> bool:
    """Whether a check that can spill (check_spills) may run on this host once no spill host can take it
    (delivery.checks_local_fallback; default true). False: it waits for a spill host (re-queues as busy, a
    wait and never a failure) and never starts here; checks that cannot spill still run here."""
    try:
        return local_fallback_of(((cfg or {}).get("delivery") or {}).get(LOCAL_FALLBACK_KEY, True))
    except ValueError:
        return True


def never_here(cfg: dict | None) -> bool:
    """Whether a check that failed on a spill host never gets a confirming rerun on this host: a workstation
    (remote_only) or delivery.checks_local_fallback false. Its failure then stands once FAIL_VERDICT_HOSTS spill
    hosts saw it, and a rerun goes only to another spill host."""
    return remote_only(cfg) or not local_fallback(cfg)


def max_load_of(v: Any) -> float | None:
    """A `delivery.checks_local_max_load` value set by `ttp config`: a positive number, or off (none)."""
    if v is None or (isinstance(v, str) and v.strip().lower() in ("", "off", "none", "null")):
        return None
    try:
        f = float(v)
    except (TypeError, ValueError):
        f = float("nan")
    if isinstance(v, bool) or not f > 0 or f == float("inf"):
        raise ValueError(f"delivery.{MAX_LOAD_KEY}: {v!r} is not a positive number or off; nothing was changed")
    return f


def max_load_setting(v: Any) -> float | str | None:
    """A `delivery.checks_local_max_load` value as `ttp config` stores it: a positive number, "off" (no ceiling,
    even with spill hosts set), or None (unset: local_ceiling's default)."""
    return "off" if isinstance(v, str) and v.strip().lower() in ("off", "none") else max_load_of(v)


def max_load(cfg: dict | None) -> float | None:
    """delivery.checks_local_max_load as set, or None (unset, off or invalid: no limit of its own)."""
    try:
        return max_load_of(((cfg or {}).get("delivery") or {}).get(MAX_LOAD_KEY))
    except ValueError:
        return None


def local_ceiling(cfg: dict | None) -> tuple[float | None, str]:
    """(the 1-min load above which a spillable check starts no more on this host, the rule that set it), or
    (None, ""): delivery.checks_local_max_load when the key is set (null, the old "off", included), else, with
    spill hosts set, load_near() x this host's load cores (testslots.load_cores), the line _near holds a spill
    host at too (at or above it), so a project host stays under it while a spill host has room."""
    if MAX_LOAD_KEY not in ((cfg or {}).get("delivery") or {}):
        from . import testslots
        share, cores = load_near(), testslots.load_cores()
        if not share or not hosts(cfg):
            return None, ""
        line = share * cores
        return math.nextafter(line, 0.0), f"{line:g}, the default {share:g} x this host's {cores} cores (delivery.{MAX_LOAD_KEY} is unset)"   # nextafter: "above" it is "at or above" the line
    cap = max_load(cfg)
    return cap, f"delivery.{MAX_LOAD_KEY} {cap:g}" if cap else ""


def local_load() -> float:
    """This host's 1-min load average (hostload.loads), NaN when unreadable."""
    from . import hostload
    return (hostload.loads() or (float("nan"),))[0]


def smoke_check(cmd: Any) -> bool:
    """Whether check `cmd` is a smoke-tier run (its command names a smoke tier or marker)."""
    return "smoke" in str(getattr(cmd, "run", None) or cmd).lower()


def load_hold(cmd: Any, cfg: dict | None, rank: int | None = None) -> str:
    """Why this host's load keeps spillable check `cmd` off it, else "": the 1-min load is above
    its local_ceiling. An urgent run (checkcap.is_urgent) still runs a smoke check
    here, only while checks run at nice 19 and idle IO (testslots.priority_args' defaults); a full suite
    always waits for a spill host."""
    from . import checkcap, testslots
    cap, rule = local_ceiling(cfg)
    if cap is None:
        return ""
    ld = local_load()
    if ld != ld or ld <= cap:
        return ""
    if checkcap.is_urgent(rank) and smoke_check(cmd) \
            and testslots.priority_args(cfg) == (["nice", "-n", "19"], ["ionice", "-c3"]):
        return ""
    return f"this host's 1-min load {ld:.1f} is over its ceiling: {rule}"


def held_here(cmd: Any, cfg: dict | None, rank: int | None = None) -> str:
    """Why spillable check `cmd` may not run here when no spill host takes it ("" = it may): delivery.
    checks_local_fallback is false, or load_hold. Checks that cannot spill, or no spill hosts set: ""."""
    if not hosts(cfg) or not check_spills(cmd, cfg):
        return ""
    if not local_fallback(cfg):
        return f"delivery.{LOCAL_FALLBACK_KEY} is false"
    return load_hold(cmd, cfg, rank)


def hold_here(cmd: Any, cfg: dict | None, rank: int | None = None) -> str:
    """The line a spillable check `cmd` waits with instead of running here (held_here: delivery.
    checks_local_fallback false, or this host's load above delivery.checks_local_max_load for a run of
    `rank` while the last pick found a spill host busy: LAST_BUSY), naming each spill host and why the
    last pick skipped it, else "": it runs here."""
    if not (reason := held_here(cmd, cfg, rank)) or (local_fallback(cfg) and not LAST_BUSY):
        return ""   # over the load limit it waits only for a host that is up and busy; none is: it goes on here
    why = "; ".join(LAST_SKIPPED) or "none could take it"
    return f"no spill host could run {cmd} and {reason}, so it waits and does not run on this host: {why}"


def held_backoff_s(tries: int) -> float:
    """The wait before held try `tries` (0 first) looks for a spill host again: HELD_BACKOFF_MIN_S doubling,
    at most HELD_BACKOFF_MAX_S."""
    wait = HELD_BACKOFF_MIN_S
    for _ in range(max(0, tries)):
        wait = min(HELD_BACKOFF_MAX_S, wait + wait)
        if wait == HELD_BACKOFF_MAX_S:
            break
    return wait


def install_of(v: Any) -> bool:
    """A `checks.spill_install` value set by `ttp config`: true or false."""
    try:
        return first_of(v)
    except ValueError:
        raise ValueError(f"checks.{INSTALL_KEY}: {v!r} is not true or false; nothing was changed") from None


def may_install(cfg: dict | None) -> bool:
    """Whether a spill host may build the pinned checks env from its package index (checks.spill_install;
    unset or malformed: no). No: a host without a ready env takes no check (runnerenv.remote_lines)."""
    checks = (cfg or {}).get("checks")
    try:
        return install_of(checks.get(INSTALL_KEY, False)) if isinstance(checks, dict) else False
    except ValueError:
        return False


def config_of(project_dir: str) -> dict | None:
    """The settings of the project at `project_dir` as they are now; None for a folder that is no project, or
    settings that cannot be read."""
    from .project import Project
    try:
        p = Project(project_dir)
        return p.config() if p.exists() else None
    except Exception:
        return None


def first(cfg: dict | None) -> bool:
    """Whether a run that may spill tries the spill hosts before it takes a place here (delivery.checks_spill_first,
    default true): this machine keeps only the checks that cannot spill. False: it spills only after waiting
    after_s() here."""
    v = ((cfg or {}).get("delivery") or {}).get(FIRST_KEY)
    try:
        return True if v is None else first_of(v)
    except ValueError:
        return True


def remote_only_of(v: Any) -> bool | None:
    """A `delivery.checks_remote_only` value set by `ttp config`: true, false, or auto (None: this machine's kind)."""
    if v is None or isinstance(v, bool):
        return v
    t = str(v).strip().lower()
    if t == "auto":
        return None
    try:
        return first_of(v)
    except ValueError:
        raise ValueError(f"delivery.{REMOTE_ONLY_KEY}: {v!r} is not true, false or auto; nothing was changed") from None


def remote_only(cfg: dict | None) -> bool:
    """Whether a heavy run that may spill waits for a busy spill host instead of taking a place here
    (delivery.checks_remote_only; default auto: on a workstation, a laptop or desktop where the user works,
    netwait.workstation, and off on a server). Only with spill hosts set and spill first on (first): the run
    falls back here only once no host is busy, every one out of reach or unusable (LAST_BUSY empty). Light
    checks (checklane) never wait for it: they run here at once."""
    if not hosts(cfg) or not first(cfg):
        return False
    try:
        v = remote_only_of(((cfg or {}).get("delivery") or {}).get(REMOTE_ONLY_KEY))
    except ValueError:
        v = None
    if v is not None:
        return v
    if (t := os.environ.get(REMOTE_ONLY_ENV)) in ("0", "1"):
        return t == "1"
    from . import netwait
    return netwait.workstation(cfg)


def workers(cores: int, load: float | None, reserved: int = 0, cap: int = 0) -> int:
    """The test workers a run spilled to a host of `cores` takes: the cores its 1-minute `load` leaves idle,
    less the `reserved` workers this machine's runs were granted there whose load may not show yet
    (_pending_cores), at most `cap` (one run's limit, testslots.sizes) and its cores, at least 1; 0 when the
    load did not read (the run then sizes itself)."""
    if load is None or cores <= 0:
        return 0
    return max(1, min(cap or cores, cores, int(cores - load) - reserved))


def workers_why(cores: int, load: float | None, reserved: int = 0, cap: int = 0) -> tuple[int, str]:
    """workers(), and what sized it, for the spill line and status (no silent throttling): the host's idle
    cores, those `reserved` for this machine's runs just granted there, one run's limit `cap`
    (checks.test_run_max), and why a run gets a single worker."""
    n = workers(cores, load, reserved, cap)
    if not n:
        return 0, "test workers it sizes itself (the host's load did not read)"
    raw = int(cores - load)
    why = f"{n} test worker(s), its idle cores (load {load:g} of {cores})"
    if reserved:
        why += f", less {reserved} reserved for this machine's runs just granted there"
    if cap and n == cap and cap < min(cores, raw - reserved):
        why += f", at most {cap} per run (limit checks.test_run_max)"
    if raw - reserved < 1:
        why += (f"; only 1 because {max(0, raw)} core(s) are idle"
                + (f" and {reserved} are reserved for this machine's runs just granted there" if reserved else ""))
    return n, why


def _size(cfg: dict, host: str) -> tuple[int, str]:
    """workers_why for a run to `host` from its last probe (_READ), less the workers this machine's runs were
    granted there that its load may not show yet (_pending_cores): call it under the host's reservation lock (pick) to claim."""
    from . import testslots
    cores, load = _READ.get(host, (0, None))
    top = testslots.sizes(cfg, cores) if cores > 0 else None   # one run's limit, sized to that host
    return workers_why(cores, load, _pending_cores(host, cores) if cores > 0 else 0, top[1] if top else 0)


def load_near() -> float:
    """checks.spill_load_near (TTP_CHECKS_SPILL_LOAD_NEAR, else the account's; default LOAD_NEAR): no check
    starts on a spill host whose 1-minute load plus this machine's runs granted there and not yet in it is at
    or above this x its cores. Account-wide, like the reservations it reads (pick)."""
    from .diskgate import _limit
    return _limit("spill_load_near", LOAD_NEAR)


def hold_s() -> float:
    """checks.spill_hold_s (TTP_CHECKS_SPILL_HOLD_S, else the account's; default LOAD_LAG_S): how long a
    run's granted workers on a spill host count as its load (_pending_cores) unless the run ends first."""
    from .diskgate import _limit
    return _limit("spill_hold_s", LOAD_LAG_S)


def _probe_all(items: list[tuple[str, bool]], p=None) -> dict:
    """probe() of each (host, beside_device), at once: a pick compares them all, so none waits on another's ssh."""
    items = list(dict.fromkeys(items))
    if len(items) <= 1:
        return {h: probe(h, b, p) for h, b in items}
    from concurrent.futures import ThreadPoolExecutor
    deadline = PROBE_DEADLINE.get()
    def one(hb):
        token = PROBE_DEADLINE.set(deadline)
        try:
            return probe(*hb, p)
        finally:
            PROBE_DEADLINE.reset(token)
    with ThreadPoolExecutor(max_workers=min(8, len(items))) as ex:
        got = list(ex.map(one, items))
    return {h: r for (h, _), r in zip(items, got)}


def workers_env(n: int) -> dict:
    """The grant a spilled run's commands see for `n` workers (testslots: what xdist's `-n auto` and a held
    grant read); {} for 0."""
    from . import testslots
    return {testslots.SLOTS_ENV: str(n), testslots.HELD_ENV: str(n), testslots.XDIST_ENV: str(n)} if n > 0 else {}


_HISTORY_GIT = ("diff", "log", "rev-list", "merge-base", "show", "range-diff", "cherry", "describe", "shortlog",
                "whatchanged", "blame")


def needs_history(c: Any) -> bool:
    """Whether a simple command of check `c` runs a git command that reads commits (_HISTORY_GIT: `git diff
    --check <base>`, `git log`), after its wrappers or in a shell's -c script, which a spill host's copy (one commit,
    remotecheck) lacks; a line that does not parse counts."""
    from . import testslots
    try:
        segs = testslots._segments(str(c))
    except (ValueError, IndexError):
        return True
    for seg in segs:
        words = [w for _, _, w in seg]
        i = 0
        while i < len(words) and (re.match(r"[A-Za-z_]\w*=|-|\d", words[i])
                                  or testslots._base(words[i]) in testslots._WRAPPERS):
            i += 1
        if i < len(words) and testslots._base(words[i]) in _SHELLS:   # a shell's -c script, as needs_cli
            opt = next((j for j in range(i + 1, len(words)) if re.fullmatch(r"-[a-z]*c[a-z]*", words[j])), None)
            if opt is not None and opt + 1 < len(words) and needs_history(words[opt + 1]):
                return True
        if i >= len(words) or testslots._base(words[i]) != "git":
            continue
        i += 1
        while i < len(words) and words[i].startswith("-"):   # git's own options; -C and -c take a value
            i += 2 if words[i] in ("-C", "-c", "--git-dir", "--work-tree", "--namespace") else 1
        if i < len(words) and words[i] in _HISTORY_GIT:
            return True
    return False


def check_spills(c: Any, cfg: dict | None = None) -> bool:
    """Whether check `c` may run on a spill host: it names no host of its own and has no spill host yet (a
    project's delivery.checks_host, its default_host, does not keep it there; host "local", or an agent
    CLI it runs (needs_cli), only with `"spill": true`), in a clean checkout, does not say `"spill": false`, and is unwrapped unless it
    has a remote wrapper (push.spill_wrap_of; one that does not parse keeps it here) or `cfg` says its
    wrappers need no device (wrapped_ok)."""
    from . import cleantree, push
    opt = getattr(c, "spill", None)
    own = getattr(c, "spill_host", "") or getattr(c, "host", "")
    if opt is False or getattr(c, "keep_here", False) or own not in ("", remotecheck.LOCAL) or cleantree.authoring(c):
        return False
    if (getattr(c, "host", "") == remotecheck.LOCAL or needs_cli(c) or needs_history(c)) and opt is not True:
        return False
    if host_path(c):   # `"spill": true` cannot make a path of this machine exist there
        return False
    if needs_runtime(c):   # nor can it install the runtime the plan step runs
        return False
    try:
        remote_wrap = push.spill_wrap_of(c, cfg)
    except ValueError:
        return False
    return bool(remote_wrap) or wrapped_ok(cfg) or not getattr(c, "wrap", ())


def why_here(c: Any, cfg: dict | None = None) -> str:
    """Why check `c` may not spill (check_spills false), for the run's log and `ttp checks status`; "" when
    it may. Model-free, read in check_spills' order."""
    from . import cleantree, push
    opt = getattr(c, "spill", None)
    if opt is False or getattr(c, "keep_here", False):
        return 'it says "spill": false'
    if push.remote_host(c):
        return f"it runs on its own host {push.remote_host(c)}"
    if cleantree.authoring(c):
        return 'it runs in the authoring worktree ("cwd": "authoring")'
    if opt is not True:
        if getattr(c, "host", "") == remotecheck.LOCAL:
            return 'it says "host": "local"'
        if needs_cli(c):
            return "it runs an agent CLI, which spill hosts lack"
        if needs_history(c):
            return "it reads commits with git, which the one-commit copy there lacks"
    if host_path(c):
        return ("it names a path of this machine (outside the system folders), which a spill host, "
                "given a copy of the commit only, lacks")
    if needs_runtime(c):
        return "it runs the harness's own check-plan, which needs this machine's runtime and the change's base"
    if check_spills(c, cfg):
        return ""
    return "it runs behind a wrapper that has no spill wrapper (checks.spill_wrap_cmd) for spill hosts"


def here_why(cmds: list, cfg: dict | None = None) -> str:
    """Why a run of `cmds` stays on this machine (spillable false): each check that may not spill and its
    reason (why_here), else that none may; "" when it may spill."""
    if spillable(cmds, cfg):
        return ""
    whys = [f"{str(c)[:80]}: {w}" for c in cmds if (w := why_here(c, cfg))]
    return "its checks cannot spill (" + ("; ".join(whys[:3]) if whys else "none may") + ")"


def needs_cli(c: Any) -> bool:
    """Whether a simple command of check `c` runs an agent CLI (AGENT_CLIS) after its wrappers, or in a
    shell's -c script; a line that does not parse counts (it stays here). A script file that runs one is
    not seen: such a check says `"host": "local"`."""
    from . import testslots
    try:
        segs = testslots._segments(str(c))
    except (ValueError, IndexError):
        return True
    for seg in segs:
        words = [w for _, _, w in seg]
        i = 0
        while i < len(words) and (re.match(r"[A-Za-z_]\w*=|-|\d", words[i])
                                  or testslots._base(words[i]) in testslots._WRAPPERS):
            i += 1
        if i < len(words) and testslots._base(words[i]) in AGENT_CLIS:
            return True
        # A shell's -c script (`sh -c "claude ..."`, `bash -lc ...`) is read the same way.
        if i < len(words) and testslots._base(words[i]) in _SHELLS:
            opt = next((j for j in range(i + 1, len(words)) if re.fullmatch(r"-[a-z]*c[a-z]*", words[j])), None)
            if opt is not None and opt + 1 < len(words) and needs_cli(words[opt + 1]):
                return True
    return False


def _host_word(w: str) -> bool:
    """Whether word `w` (or the value of a `VAR=` / `--opt=` word) is a path of this machine: absolute,
    `~` or `$HOME`, outside _SYSTEM_DIRS."""
    for v in (w, w.split("=", 1)[1] if "=" in w else ""):
        if v.startswith(("~", "$HOME", "${HOME}")):
            return True
        if v.startswith("/") and not v.startswith("//") and not (v + "/").startswith(_SYSTEM_DIRS) \
                and v not in ("/", "/dev/null"):
            return True
    return False


def host_path(c: Any) -> bool:
    """Whether check `c` names a path of this machine (_host_word) in any simple command or a shell's -c
    script, which a spill host, given a copy of the commit only, lacks; a line that does not
    parse counts (it stays here). A path inside the checkout counts too: the copy there sits elsewhere."""
    from . import testslots
    try:
        segs = testslots._segments(str(c))
    except (ValueError, IndexError):
        return True
    for seg in segs:
        words = [w for _, _, w in seg]
        target = False
        for j, w in enumerate(words):
            if target or re.match(r"&?\d*>", w):   # an output redirection writes there (`>f`, `> f`): any host can
                target = not target and bool(re.fullmatch(r"&?\d*>[>|&]?", w))
                continue
            if _host_word(w[1:] if w.startswith("<") else w):
                return True
            if testslots._base(w) in _SHELLS:   # its -c script (`bash -lc '...'`) is read the same way
                opt = next((k for k in range(j + 1, len(words)) if re.fullmatch(r"-[a-z]*c[a-z]*", words[k])), None)
                if opt is not None and opt + 1 < len(words) and host_path(words[opt + 1]):
                    return True
    return False


def needs_runtime(c: Any) -> bool:
    """Whether check `c` is the harness's own check-plan step (`ttp check-plan --purpose harness ...`,
    the exact shape push.harness_plan_problem allows): it needs the runtime installed on this machine
    and the change's base env (TTP_CHECK_BASE), which no spill host has, so it never spills."""
    from . import push
    return not push.harness_plan_problem(str(c))


def stays_here(c: Any, cfg: dict | None = None) -> bool:
    """Whether check `c` runs on this machine while the rest of its run spills: it may not spill only because
    it says `"host": "local"`, runs an agent CLI (needs_cli), reads commits with git (needs_history), names
    a path of this machine (host_path), and it is cheap enough to run beside the spilled part without a
    checks slot here (no test suite or build: checklane.run_class), unwrapped and in a clean checkout. The
    plan step (needs_runtime) never is: it runs its definition's commands, which run_class cannot see."""
    from . import checklane, cleantree, push
    if getattr(c, "spill", None) is not None or getattr(c, "keep_here", False) or push.remote_host(c) \
            or cleantree.authoring(c) or getattr(c, "wrap", ()) or needs_runtime(c):
        return False
    if getattr(c, "host", "") != remotecheck.LOCAL and not needs_cli(c) and not needs_history(c) \
            and not host_path(c):
        return False
    return checklane.run_class([c], cfg) != checklane.SUITE


def spillable(cmds: list, cfg: dict | None = None) -> bool:
    """Whether a run of `cmds` may spill: one check at least may (check_spills) and each other one runs
    on its own host ("host": push.remote_host, which keeps it there) or here beside it (stays_here). A
    worker's extra local pytest beside the project's host-pinned suite so spills too, never waiting for a
    checks slot here."""
    from . import push
    spills = [check_spills(c, cfg) for c in cmds]
    return any(spills) and all(ok or push.remote_host(c) or stays_here(c, cfg) for ok, c in zip(spills, cmds))


def target(spec: str, known: dict | None = None) -> tuple[str, str]:
    """(machine alias, ssh host) of spill host `spec`: an alias of the machines list is both; `alias:host`
    whose alias is in the list (and `spec` itself is not) is one host of that machine, which has several."""
    from . import machines
    known = machines.load() if known is None else known
    m, sep, h = spec.partition(":")
    if spec not in known and sep and h and m in known:
        return m, h
    return spec, spec


def allowed(p, cfg: dict, alias: str) -> str:
    """"" when the project may run checks on spill host `alias`, else why not: its machine (target) must be
    allowed, and neither the machine nor its host paused. Only structured settings list a host (the
    project's own list, the account's pool), never charter wording; a `serving` tag in the machines list,
    the user's pauses and holds still keep a listed host off."""
    from . import lockprobe, machine_ledger as ml, machines
    known = machines.load()
    machine, host = target(alias, known)
    if machine not in known:
        return "not in the machines list (ttp machines add)"
    if machines.retired(known.get(machine)):
        return "retired in the machines list"
    if ban := banned(alias, known):
        return f"banned for every project by the account's {NO_SPILL_KEY} ({ban})"
    if tagged := serving(alias, known):
        return f"tagged serving in the machines list ({tagged})"
    if is_excluded(cfg, alias, known):
        return f"excluded by the project (delivery.{EXCLUDE_KEY})"
    if alias in untrusted_hosts(cfg):
        return f"its {SSH_CONFIG_KEY} is no longer an absolute file only this user may write (fix the file or the entry)"
    if alias not in _own_hosts(cfg) and alias not in account_hosts() and machine not in account_hosts():
        name = getattr(p, "name", "") or "<project>"
        return (f"not a spill host of this project (add it with `ttp config {name} delivery.{KEY} "
                f"'{json.dumps([*_own_hosts(cfg), alias])}'`)")
    for n in dict.fromkeys([machine, host]):
        if (held := lockprobe.pause(p, cfg, n)) is not None:
            return f"paused{': ' + str(held.get('reason')) if isinstance(held, dict) and held.get('reason') else ''}"
        if got := paused_elsewhere(p, n, known.get(n)):
            who, held = got
            return f"paused by {who}{': ' + str(held.get('reason')) if held.get('reason') else ''}"
    if closed := ml.no_ssh([machine, host]):
        return f"held, not probed ({next(iter(closed.values()))})"
    return ""


def paused_elsewhere(p, alias: str, machine: Any = None) -> tuple[str, dict] | None:
    """(who, pause) of a pause of `alias` or its machine's host name (`hostname`, short name too) that this project's own lookup
    (lockprobe.pause) does not see: a shared pause file of a name this project does not share, or
    another project's own pause, read-only from each registered project on this machine. None when none;
    an unreadable project is skipped, never a pause."""
    from . import globalcap, project, shared
    from .db import PAUSED_RESOURCES_KEY
    host = str(machine.get("hostname") or "") if isinstance(machine, dict) else ""
    names = [n for n in dict.fromkeys([alias, host, host.split(".")[0]]) if n]
    for n in names:
        try:
            pz = shared.read_pause(n)
        except Exception:
            pz = None
        if isinstance(pz, dict):
            return str(pz.get("project") or "a shared pause"), pz
    for name, e in sorted((project.load_registry().get("projects") or {}).items()):
        if name == p.name or not isinstance(e, dict) or not e.get("dir") \
                or e.get("host") not in (None, project.hostname()):
            continue
        db_path = Path(str(e["dir"])) / project.FOLDER / "state" / "project.db"
        try:
            if not db_path.is_file():
                continue
            conn = globalcap.connect_ro(db_path)
            try:
                r = conn.execute("SELECT value FROM kv WHERE key=?", (PAUSED_RESOURCES_KEY,)).fetchone()
            finally:
                conn.close()
            paused = json.loads(r[0]) if r and r[0] else {}
        except Exception:
            continue
        for n in names:
            if isinstance(paused, dict) and isinstance(pz := paused.get(n), dict):
                return name, pz
    return None


def probe(alias: str, beside_device: bool = False, p=None) -> tuple[int, str, str]:
    """(free slots, "", note) on `alias`, or (0, why it cannot take a check now, note): why names a device
    holder the probe's scan found (_device_holders); note says why that scan did not read, else "". With
    `beside_device` a holder found keeps no run off: it is the note instead (starting DEVICE_WHY). `p`: the
    project the caller knows, whose ssh_config entry for `alias` the login reads (remotecheck._config_args)."""
    from . import checklane, machine_ledger as ml
    if closed := ml.no_ssh([alias]):   # held or out whole: no ssh at all
        return 0, f"held, not probed ({closed[alias]})", ""
    deadline = PROBE_DEADLINE.get()
    for attempt in range(PROBE_TIMEOUT_TRIES):
        left = None if deadline is None else deadline - time.monotonic()
        if left is not None and left < PROBE_MIN_LEFT_S:
            return 0, "its spill re-probe window ended; not probed", ""
        window = PROBE_TIMEOUT_S * (attempt + 1)   # each try waits longer (30, 60, 90 s): a slow link still logs in
        try:
            r = subprocess.run(remotecheck._ssh(alias, _probe_script(), p=p), stdin=subprocess.DEVNULL,
                               capture_output=True, text=True,
                               timeout=window if left is None else min(window, left))
            break
        except subprocess.TimeoutExpired:
            if left is not None and left < window:
                return 0, "its spill re-probe window ended; not probed", ""
            if attempt + 1 == PROBE_TIMEOUT_TRIES:
                # A stalled login is the link's, not the host's: not backed off (_failed), tried again next pick.
                return 0, f"its login stalled past {window} s on {PROBE_TIMEOUT_TRIES} probes (the link, not held against it)", ""
            delay = PROBE_RETRY_DELAY_S
            if deadline is not None:
                delay = min(delay, max(0.0, deadline - time.monotonic()))
            time.sleep(delay)
        except OSError as e:
            return _failed(alias, f"cannot run ssh: {e}")
    if r.returncode == 255:
        from . import sshagent
        if sshagent.locked(r.stderr or ""):
            return 0, f"ssh cannot reach it: {sshagent.WHY}", ""   # this machine's agent, not the host
        last = (r.stderr.strip().splitlines() or ["exit 255"])[-1]
        if re.search(r"Connection (reset|closed) by\b", last):   # a cut link, not a refusal by the host
            return 0, f"its link was cut: {last} (not held against it)", ""
        return _failed(alias, f"ssh cannot reach it: {last}")
    if r.returncode == 3:
        return 0, "it lacks git or tar", ""
    m = re.search(r"^ttp-spill (\d+) (\d+) (\d+)(?: (\d+(?:\.\d+)?|-))?$", r.stdout, re.M)
    if r.returncode != 0 or not m:
        return _failed(alias, f"its probe failed (exit {r.returncode})")
    busy, note = _device_holders(r.stdout)
    if busy and not beside_device:
        return 0, busy, ""
    note = busy or note
    cores, mem_kib, running = (int(x) for x in m.groups()[:3])
    load = float(m[4]) if m[4] and m[4] != "-" else None
    _READ[alias] = (cores, load)
    _note_host(alias, cores=cores, load=load)
    _CHECKS_RUNNING[alias] = running
    # This machine's runs granted there in the last hold_s count as load already: many picks at once
    # each see the same 1-minute load, which shows none of them yet. pick checks again as it claims (_near).
    seen = None if load is None else load + _pending_cores(alias, cores)
    if why := _near(cores, load, seen, running):
        return 0, why, note
    n = checklane.host_slots(cores, mem_kib / (1024 * 1024) if mem_kib else None, seen, running)
    if n > 0:
        return n, "", note
    return 0, (f"its {running} running check(s) fill it" if load is None
               else f"its idle cores and memory fit no check now (load {load:g} of {cores} cores, "
                    f"{running} check(s) running)"), note


def _near(cores: int, load: float | None, seen: float | None, running: int | None = None,
          line: float | None = None) -> str:
    """Why no check starts on a host of `cores` whose 1-minute `load` is `seen` with this machine's runs granted
    there and not in it yet: at or above load_near() x its cores (0: the gate off), or above the host entry's
    own `line` (max_load); else ""."""
    f = load_near()
    if load is None or seen is None or cores <= 0:
        return ""
    more = f", {seen - load:g} more for this machine's runs just started" if seen > load else ""
    if line and seen > line:
        return f"its load is above its own line (load {load:g}{more}; no check starts above {line:g}, its max_load)"
    if not f or seen < f * cores:
        return ""
    return (f"its load is near its cores (load {load:g}{more}"
            + f", of {cores} cores; no check starts at {f:g} x or above (checks.spill_load_near)"
            + (f", {running} check(s) running)" if running is not None else ")"))


def _line_why(host: str, lim: dict) -> str:
    """_near for `host` from its last probe (_READ) and this machine's runs just granted there, under the host
    entry's own load line (lim, from limits)."""
    cores, load = _READ.get(host, (0, None))
    return _near(cores, load, None if load is None else load + _pending_cores(host, cores),
                 line=lim.get(LOAD_LINE_KEY))


def _failed(alias: str, why: str) -> tuple[int, str, str]:
    """probe's answer for a host that did not answer: backed off (_note_host)."""
    _note_host(alias, failed=why)
    return 0, why, ""


_OUT_OF_REACH = ("ssh ", "cannot run ssh", "it lacks", "its probe failed", "its pre-run hook error",
                 "held, not probed", "its spill re-probe window ended", "its login stalled", "its link was cut")   # probe and hook
LAST_BUSY: list[str] = []   # the hosts the last pick skipped only as busy (remote_only waits for them)
LAST_SKIPPED: list[str] = []   # each host the last pick skipped, "host (why)" (hold_here names them)
_READ: dict[str, tuple[int, float | None]] = {}   # the last probe's (cores, load) per host: pick sizes a run's workers from it
_CHECKS_RUNNING: dict[str, int] = {}   # the last probe's running checks per host: _claim counts in-flight claims beyond them
SPILL_WAIT_TEXT_MAX = 20000   # characters of a held-host spill event before it is cut
PINNED_POLL_S = 15.0   # how often a run pinned to a full host probes it again (admit_pinned)


def ordered_refusals(skipped: list[str]) -> list[str]:
    """Spill refusals with the project hook's actionable text first, otherwise in pick order."""
    return sorted(skipped, key=lambda why: "its pre-run hook" not in why)


def _waiter(since: float) -> str:
    """This process's held-host wait, as its spill item lists it among its waiting runs."""
    return f"{os.getpid()}:{int(since)}"


def spill_wait_settle(p, since: float) -> None:
    """This held-host wait ended: it leaves its cause's item, which retires once no run waits for it; never
    interrupt the checks run."""
    try:
        from . import queuewait
        queuewait.leave_checks_spill(p.db, lambda w: w.get("id") == _waiter(since))
    except Exception:
        pass


def _reason_cause(reason: str) -> str:
    """A spill host's refusal `reason` ("<alias> (<why>)") as part of a wait's cause: the alias as written
    (screen.normalize would read spill-01 and spill-02 as one host), the rest normalized."""
    from . import screen
    alias, sep, why = reason.partition(" (")
    return alias + sep + screen.normalize(why) if sep else screen.normalize(reason)


def spill_wait_cause(held: str) -> str:
    """A held-host spill wait's cause: the project-host hold `held` and the last pick's spill refusals, counts and
    ages aside."""
    from . import screen
    return hashlib.sha1("\n".join([screen.normalize(held), *sorted(map(_reason_cause, LAST_SKIPPED))])
                        .encode()).hexdigest()[:16]


def spill_wait_event(p, held: str, since: float) -> bool:
    """Tell the coordinator why this process's held-host spill wait has no host, once per cause
    (spill_wait_cause): a run joins the cause's open item as another waiting run, and a new item an active
    `daemon` observation_mute covers is recorded muted (queuewait.hold_muted_checks_spill keeps its mute clock running).
    Whether it queued a new item; never stop the checks."""
    from . import locks, obligations, queuewait, screen
    reasons = LAST_SKIPPED   # pick already put the project hook's text first
    now = time.time()
    text = (f"Checks spill wait: the project host has been held for {max(0, int(now - since))} s and no spill host "
            f"could take the checks. Project host: {held}\nSpill host reasons (project hook output first):\n"
            + ("\n".join(reasons) if reasons else "No per-host refusal was recorded."))
    if len(text) > SPILL_WAIT_TEXT_MAX:   # a hook may print a lot: the item shows in every coordinator prompt
        text = text[:SPILL_WAIT_TEXT_MAX] + f"\n[cut: the reasons were longer than {SPILL_WAIT_TEXT_MAX} characters]"
    cause = spill_wait_cause(held)
    ep = f"{queuewait.CHECKS_SPILL}{cause}"
    task = os.environ.get("TTP_TASK") or ""
    tid = int(task) if task.isdigit() else None
    me = {"id": _waiter(since), "owner": locks.taker(), "task": tid}
    try:
        with p.db.tx():
            ev = p.db.one("SELECT id, status, data FROM events WHERE kind=? AND data LIKE ? AND data LIKE ? "
                          "ORDER BY id DESC LIMIT 1", (queuewait.KIND, f'%"episode": "{ep}"%', queuewait.WAITED_LIKE))
            if ev:
                data = json.loads(ev["data"])
                it = data["must_act"]
                it["waiters"].append(me)
                it["tasks"] = list(dict.fromkeys(it["tasks"] + ([tid] if tid is not None else [])))
                p.db.x("UPDATE events SET data=? WHERE id=?", (json.dumps(data), ev["id"]))
                return False
            status = "muted" if screen.count_muted(p.db, "daemon", text, "normal", now, key=ep) else "queued"
            data = {"must_act": {"key": f"qwait-checks-spill-{cause}-{int(now)}", "chat": "all",
                                 "tasks": [tid] if tid is not None else [], "kind": "queue_wait", "episode": ep,
                                 "waiters": [me], "whole_text": True, "once": True}}
            return obligations._raise(p.db, now, f"checkspill:held-wait:{cause}:{_waiter(since)}:{uuid.uuid4().hex}", "queue_wait",
                                      text, tid, data, severity="normal", status=status, limit=None) \
                and status == "queued"
    except Exception:   # an event is best-effort: a database fault never interrupts the checks wait
        return False


def claim_dir() -> Path:
    from . import checkcap
    return checkcap.slot_dir() / "spill"


def route_down_why(alias: str, now: float | None = None) -> str:
    """"ssh route down: ..." when the newest shared health check of spill host `alias` (spillhealth), under any
    wrapper tag, failed on ssh within ROUTE_FRESH_S, else "". The route belongs to the host, not to one wrapper,
    and a host its pre-run hook skips is not re-probed under this project's tag. The pick tests it before the
    host's lock: a held lock on a host that cannot be reached is no reason to wait for it."""
    from . import spillhealth
    now = time.time() if now is None else now
    r = spillhealth.newest(alias)
    age = now - float(r.get("at") or 0)
    if r.get("state") != "fail" or not str(r.get("why") or "").startswith("ssh failed") or age >= ROUTE_FRESH_S:
        return ""
    return f"ssh route down: its health check failed {max(0, int(age))} s ago ({r['why']})"


def lock_busy(p, cfg: dict, alias: str) -> str:
    """"" when the machine lock of spill host `alias` (and its host's, for one host of a machine: target) is
    free for a shared taker (as `ttp lock --probe --shared` answers), else why not: "busy (held by ...; N waiting)"."""
    from . import lockprobe
    if beside_machine(alias):   # a device holder's lock never keeps this CPU run off
        return ""
    for res in dict.fromkeys(target(alias)):
        try:
            rc, said = lockprobe.answer(p, cfg, res, shared_mode=True)
        except OSError as e:
            return f"its lock cannot be read: {e}"
        if rc != 0:
            return str(said).split(": ", 1)[-1]
    return ""


def _device_names(cfg: dict, alias: str, known: dict | None = None) -> list[str]:
    """`alias`'s device names: `<alias>-device`, the device names its machines-list `shared` entry gives, and
    the config's device.locks on it (the alias, `<alias>-...` or `<alias>:...`); the alias itself when its
    machine is tagged `device` and not BESIDE_TAG (a device job there holds the plain alias lock)."""
    from . import locks, machines
    known = machines.load() if known is None else known
    dev = locks.device_locks(cfg)
    names = [alias + DEVICE_SUFFIX]
    got = (known.get(alias) or {}).get("shared")
    if isinstance(got, list):
        names += [x for x in got if isinstance(x, str) and x and x != alias and (x.endswith(DEVICE_SUFFIX) or x in dev)]
    names += sorted(d for d in dev if d == alias or d.startswith((alias + "-", alias + ":")))
    if _device_tagged(known, alias):
        names.append(target(alias, known)[0])
    return list(dict.fromkeys(names))


def _device_tagged(known: dict, alias: str) -> bool:
    """Whether the machine of `alias` is tagged `device` and not BESIDE_TAG (beside_machine)."""
    from . import machines
    return "device" in machines._tags_of(known.get(target(alias, known)[0]) or {}) and not beside_machine(alias)


def device_locks_of(cfg: dict, alias: str, known: dict | None = None) -> list[str]:
    """The `ttp lock` resources that are `alias`'s device: each of its device names (_device_names) under its
    own name (another project holds it so in the shared locks) and as the lock this project's `ttp lock`
    takes for it (locks.canonical, device.locks' first name)."""
    from . import locks
    return list(dict.fromkeys(r for n in _device_names(cfg, alias, known) for r in (n, locks.canonical(cfg, n))))


def _lock_held(p, cfg: dict, res: str, shared_too: bool = True) -> str:
    """"" when nobody holds, reserves or waits for lock `res`, here (where this project's `ttp lock` takes
    it) or, with `shared_too`, in the user's shared locks (another project that shares it), else the probe's
    line. A lock held only by pool check runs (_spill_only) counts as free."""
    from . import lockprobe, locks, shared
    dirs = list(dict.fromkeys([shared.locks_dir(p, res, cfg), *([shared.root() / res] if shared_too else [])]))
    for d in dirs:
        paths = list(dict.fromkeys([*locks.slot_paths(d, res, shared.slots(p, res, cfg)),
                                    *sorted(Path(d).glob(f"{res}.*.lock"))]))
        if not (locks.probe(d, res, paths, shared=True) and locks.probe(d, res, paths)) \
                and not _spill_only(d, res, paths):
            return lockprobe.line(res, False, d, res, paths, p)
    return ""


def _spill_only(d, res: str, paths: list) -> bool:
    """Whether lock `res` in `d` is held only by pool check runs (_take_hold's label has SPILL_MARK), with nobody
    waiting for it or reserving it: such a hold is no device job. A taken slot whose label lacks the mark or
    does not read, or no holder found at all, is not."""
    from . import locks
    if locks.reserved_by(locks.reserve_path(d, res)) or locks.queued(d, res):
        return False
    try:
        held = [locks.read_label(x) for x in paths if locks._slot_labels([x])] + locks.shared_holders(paths)
    except (OSError, ValueError):
        return False
    return bool(held) and all(isinstance(h, dict) and all(h.get(k) == v for k, v in SPILL_MARK.items())
                              for h in held)


def _job_name(row: Any) -> str:
    if isinstance(row, dict):
        row = row.get("id") or row.get("job_id") or row.get("name") or row
    return str(row)[:80]


def running_job(data: Any) -> str:
    """The first running job a broker's status JSON reports, in a few words, else "". Job rows are a list
    under jobs, running_jobs, active_jobs or running (a `jobs` row counts only while its state or status
    says it runs; in the others being there is running), a count above 0 under the last three, or one job
    under current_job, active_job or running_job."""
    if not isinstance(data, dict):
        return ""
    for k in _JOB_LISTS:
        v = data.get(k)
        if k != "jobs" and isinstance(v, int) and not isinstance(v, bool) and v > 0:
            return f"{v} running job(s) ({k})"
        for row in v if isinstance(v, list) else []:
            if k == "jobs" and not (isinstance(row, dict)
                                    and str(row.get("state") or row.get("status") or "").lower() in _RUNNING):
                continue
            return f"running job {_job_name(row)}"
    for k in _JOB_ONE:
        if (v := data.get(k)) and not isinstance(v, bool):
            return f"running job {_job_name(v)}"
    return ""


def broker_job(p, alias: str) -> str:
    """A running job a broker on `alias` reports (this project's heal checks with preset broker watching
    that machine), else "". A status that fails, times out (BROKER_TIMEOUT_S) or is no JSON never blocks."""
    from . import heal
    try:
        specs = [s for _, s in heal.checks(p.db) if s.get("preset") == "broker" and heal.machine_of(s) == alias]
    except Exception:
        return ""
    for s in specs:
        try:
            rc, out = heal._shell(s["status_command"], str(p.root),
                                  min(float(s.get("timeout_s") or BROKER_TIMEOUT_S), BROKER_TIMEOUT_S))
            if rc != 0:
                continue
            job = running_job(json.loads(out[out.find("{"):] if "{" in out else out))
        except Exception:
            continue
        if job:
            return f"its broker reports {job}"
    return ""


def device_busy(p, cfg: dict, alias: str) -> str:
    """"" when no device job runs on `alias` as far as this machine can tell, else why: a device lock of it
    held, reserved or waited for (device_locks_of), or a running job its broker reports (broker_job)."""
    from . import machines
    known = machines.load()
    names = _device_names(cfg, alias, known)
    for res in device_locks_of(cfg, alias, known):
        try:   # a canonical lock that is no device name of alias: only where this project's `ttp lock` takes it
            if said := _lock_held(p, cfg, res, shared_too=res in names):
                return f"a device job runs there: {said}"
        except OSError as e:
            return f"its device lock {res} cannot be read: {e}"
    return f"a device job runs there: {job}" if (job := broker_job(p, alias)) else ""


def skip_dir() -> Path:
    from . import checkcap
    return checkcap.slot_dir() / "spill-skips"


_DRY = False   # set by free_now: the gate and the probes record nothing (_note_skip, _save_state, down_why, lift)


def _note_skip(alias: str, why: str, project_name: str, own_only: bool = False) -> None:
    """Record that `alias` took no new checks because of a device job or the project's pre-run hook (skip_lines
    shows it); "" clears it
    (with `own_only`, only a skip `project_name` recorded)."""
    if _DRY:
        return
    f = skip_dir() / f"{alias}.json"
    try:
        if not why and own_only:
            try:
                if json.loads(f.read_text() or "{}").get("project") != project_name:
                    return
            except (ValueError, AttributeError):
                return
        if not why:
            f.unlink(missing_ok=True)
            return
        f.parent.mkdir(parents=True, exist_ok=True)
        from . import project
        project.durable_write(f, json.dumps({"host": alias, "why": why[:300], "at": time.time(),
                                             "project": project_name}), sync=False)
    except OSError:
        pass


def _down_file(host: str) -> Path:
    from . import checkcap
    return checkcap.slot_dir() / "spill-down" / f"{re.sub(r'[^A-Za-z0-9_.-]', '_', host)}.json"


def down_add(host: str, why: str, now: float | None = None) -> None:
    """Mark `host` down for every project on this machine (remotecheck: its pinned checks env cannot be made
    there, as on a host with no package index): pick skips it (down_why) until a run there passes its env
    step (down_clear) or DOWN_RETRY_S lets one run try again."""
    from . import project
    f = _down_file(host)
    try:
        f.parent.mkdir(parents=True, exist_ok=True)
        project.durable_write(f, json.dumps({"host": host, "why": why[:300], "at": time.time() if now is None else now,
                                             "project": Path(os.environ.get("TTP_PROJECT") or "").name}), sync=False)
    except OSError:
        pass


def down_clear(host: str) -> None:
    """`host` is usable again (a run there passed its env step, or a health probe of it passed)."""
    try:
        _down_file(host).unlink(missing_ok=True)
    except OSError:
        pass


def down_why(host: str, now: float | None = None, move: bool = True) -> str:
    """Why pick skips `host` for every project (down_add), or "". Once DOWN_RETRY_S has passed, the first
    caller gets "" and (with `move`; a status read never) moves the mark's time on, so only its run tries
    the host again."""
    now = time.time() if now is None else now
    try:
        r = json.loads(_down_file(host).read_text() or "{}")
        at = float(r.get("at") or 0)
    except (OSError, ValueError, TypeError, AttributeError):
        return ""
    if now - at >= DOWN_RETRY_S:
        if move:
            down_add(host, str(r.get("why") or ""), now)
        return ""
    return (f"down for every project here since {max(0, int((now - at) // 60))} min: {r.get('why') or 'a host fault'}; "
            f"one run tries it again {max(1, int((DOWN_RETRY_S - (now - at)) // 60))} min from now")


def _spill_busy_file(host: str) -> Path:
    from . import checkcap
    return checkcap.slot_dir() / "spill-busy" / _down_file(host).name


def _busy_record(host: str) -> dict:
    try:
        r = json.loads(_spill_busy_file(host).read_text() or "{}")
        return r if isinstance(r, dict) else {}
    except (OSError, ValueError, TypeError):
        return {}


def busy_add(host: str, why: str, now: float | None = None) -> None:
    """Mark `host` busy for every project on this machine after its spill wrapper declines a run. Each
    refusal since a check last started there (busy_clear) doubles the next retry delay, capped at the spill
    backoff maximum."""
    from . import project
    now = time.time() if now is None else now
    f = _spill_busy_file(host)
    try:
        f.parent.mkdir(parents=True, exist_ok=True)
        with open(f.with_suffix(".lock"), "a") as lk:
            fcntl.flock(lk, fcntl.LOCK_EX)
            before = _busy_record(host)
            try:
                n = int(before.get("refusals") or 1) + 1 if before else 1
            except (ValueError, TypeError):
                n = 1
            _, most = backoff_s()
            most = max(BUSY_COOL_S, most)   # wrapper refusals never cool off less than their initial protocol
            cool = min(most, BUSY_COOL_S * 2 ** (n - 1))
            project.durable_write(f, json.dumps({"host": host, "why": why[:300], "at": now,
                                                 "until": now + cool, "refusals": n}), sync=False)
    except OSError:
        pass


def _clear_older(f: Path, admitted_at: float) -> None:
    """Unlink one host-state record no newer than admission, under the writer's lock."""
    try:
        f.parent.mkdir(parents=True, exist_ok=True)
        with open(f.with_suffix(".lock"), "a") as lk:
            fcntl.flock(lk, fcntl.LOCK_EX)
            try:
                at = float(json.loads(f.read_text() or "{}").get("at") or 0)
            except (OSError, ValueError, TypeError, AttributeError):
                return   # an unreadable record is not proof it is old
            if at <= admitted_at:
                f.unlink(missing_ok=True)
    except (OSError, ValueError, TypeError):
        pass


def busy_clear(host: str, admitted_at: float | None = None) -> None:
    """End a busy record no newer than the real wrapper admission; a later concurrent refusal stands."""
    _clear_older(_spill_busy_file(host), time.time() if admitted_at is None else admitted_at)


def busy_why(host: str, now: float | None = None) -> str:
    """Why pick skips `host` as busy (busy_add, until its growing retry delay ends), or ""."""
    now = time.time() if now is None else now
    r = _busy_record(host)
    try:
        at = float(r.get("at") or 0)
        until = float(r.get("until") or at + BUSY_COOL_S)   # a record from before attempt metadata
    except (ValueError, TypeError, AttributeError):
        return ""
    if now >= until:
        return ""
    return (f"busy: its spill wrapper declined a run {max(0, int(now - at))} s ago ({r.get('why') or 'its own workload'}); "
            f"tried again {max(1, int(until - now))} s from now")


def skip_lines(now: float | None = None) -> list[str]:
    """`ttp status` and web app lines: each spill host the pool skipped for a device job or a pre-run hook in the last
    SKIP_SHOW_S, one line each, with the reason."""
    now = time.time() if now is None else now
    out = []
    for f in sorted(skip_dir().glob("*.json")) if skip_dir().is_dir() else []:
        try:
            r = json.loads(f.read_text() or "{}")
            at = float(r.get("at") or 0)
        except (OSError, ValueError, TypeError, AttributeError):
            continue
        if r.get("host") and now - at <= SKIP_SHOW_S:
            out.append(f"spill host {r['host']} takes no new checks: {r.get('why') or 'a device job runs there'}"
                       f" (seen {max(0, int((now - at) // 60))} min ago)")
    d = _down_file("x").parent
    for f in sorted(d.glob("*.json")) if d.is_dir() else []:
        try:
            host = json.loads(f.read_text() or "{}").get("host") or ""
        except (OSError, ValueError, AttributeError):
            continue
        if host and (why := down_why(host, now, move=False)):
            out.append(f"spill host {host} takes no checks: {why}")
    return out


def _take_hold(p, cfg: dict, alias: str, what: str):
    """The run's hold of `alias`'s machine lock (shared, exclusive on a device lock), or None if taken."""
    from . import hold, locks, shared
    res = locks.canonical(cfg, alias)
    paths = locks.slot_paths(shared.locks_dir(p, res, cfg), res, shared.slots(p, res, cfg))
    who = shared.holder(p, res, hold.label(hold.who(os.environ.get("TTP_TASK")), os.environ.get("TTP_RUN_ID")), cfg)
    device = res in locks.device_locks(cfg) or res.endswith("-device") or alias.endswith("-device") \
        or res in device_locks_of(cfg, alias)   # a device-tagged box's plain alias lock: exclusive too
    try:
        return (locks.try_take if device else locks.try_take_shared)(paths, who, f"ttp checks (spilled): {what}",
                                                                     extra=SPILL_MARK)
    except OSError:
        return None


class Claim:
    """This machine's hold of one slot on spill host `host`, and the run's hold of its machine lock;
    `close()` frees both."""

    def __init__(self, host: str, f, lock=None):
        self.host = host
        self.f = f
        self.lock = lock
        self.workers = 0   # the test workers the run takes there (workers); 0: it sizes itself

    def note(self, rec: dict) -> None:
        """Rewrite its claim file's record as `rec`."""
        if self.f is not None:
            try:
                self.f.seek(0)
                self.f.truncate(0)
                self.f.write(json.dumps(rec))
                self.f.flush()
            except OSError:
                pass

    def close(self) -> None:
        note_limit("", "")   # off the host: its limit line leaves status
        if self.lock is not None:
            self.lock.close()
            self.lock = None
        if self.f is not None:
            try:
                self.f.truncate(0)
            except OSError:
                pass
            self.f.close()
            self.f = None


def _claim(alias: str, free: int, rec: dict) -> Claim | None:
    d = claim_dir()
    d.mkdir(parents=True, exist_ok=True)
    # This machine's claims are among the host's running checks only once their runs started there: one
    # beyond the probe's count is still in flight and takes a free slot too, so concurrent pickers in any
    # project here never claim more than the host fits.
    ours = _ours(alias)
    if (running := _CHECKS_RUNNING.get(alias)) is not None:
        ours = min(ours, running)
    for i in range(max(0, free) + ours):
        f = open(d / f"{alias}.{i}.json", "a+")
        try:
            fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            f.close()
            continue
        f.seek(0)
        f.truncate(0)
        f.write(json.dumps(rec))
        f.flush()
        return Claim(alias, f)
    return None


def admit_pinned(p, hosts: list[str], tell, what: str = "", bound: float | None = None,
                 sleep=time.sleep, clock=time.monotonic) -> list[Claim] | None:
    """A claim on each host checks are pinned to (delivery.checks_host or a check's own "host"), taken as a
    spill pick takes one (probe's free slots, _claim counting this machine's in-flight claims), so the runs of
    every project here never start more checks there than it fits. While a host is full the run waits, told
    once per reason with its numbers and shown in status (note_limit), at most `bound` seconds (None: until
    all are claimed): None then, holding nothing. A host the probe cannot read holds no run (its checks then
    fail or pass on their own), as remoteload.held never does."""
    rec = {"project": getattr(p, "name", ""), "task": os.environ.get("TTP_TASK") or "",
           "run": os.environ.get("TTP_RUN_ID") or "", "pid": os.getpid(), "since": time.time(),
           "what": what[:300], "pinned": True}
    got: dict[str, Claim] = {}
    start, said = clock(), {}
    while True:
        for host in hosts:
            if host in got:
                continue
            free, why, _ = probe(host, True, p)
            if why.startswith(_OUT_OF_REACH):
                got[host] = Claim(host, None)   # nothing to count it by: no hold
                continue
            c = None
            if not why:
                with util.flocked(claim_dir() / f"{host}.reserve"):   # as pick claims: runs granted there since the probe count (_near)
                    cores, load = _READ.get(host, (0, None))
                    why = _near(cores, load, None if load is None else load + _pending_cores(host, cores))
                    c = None if why else _claim(host, free, {**rec, "host": host, "since": time.time()})
            if c is not None:
                got[host] = c
                continue
            why = why or (f"its {free} free check slot(s) are claimed by this machine's "
                          f"{_ours(host)} run(s) there")
            if said.get(host) != why:
                line = f"checks pinned to {host} wait for a check slot there: {why}"
                tell(line + (f" (at most {bound:.0f}s)" if bound is not None else ""))
                if p is not None:
                    note_limit(p.name, line, what)
                said[host] = why
        if len(got) == len(hosts):
            if said and p is not None:
                note_limit(p.name, "")
            return [c for c in got.values() if c.f is not None]
        if bound is not None and clock() - start >= bound:
            for c in got.values():
                c.close()
            return None
        sleep(PINNED_POLL_S)


def _ours(alias: str) -> int:
    """This machine's live claims on `alias`: they are among the host's running checks already."""
    return sum(1 for r in holders() if r.get("host") == alias)


def _state_file(host: str) -> Path:
    return claim_dir() / f"{host}.state"   # not *.json: holders reads those as claims


def host_state(host: str) -> dict:
    """What this machine last learned of spill host `host` (_note_host): its cores and load at `at`, and
    while it failed to answer, `fails` in a row and `until` (no probe before)."""
    try:
        r = json.loads(_state_file(host).read_text() or "{}")
    except (OSError, ValueError):
        return {}
    return r if isinstance(r, dict) else {}


def _note_host(host: str, cores: int = 0, load: float | None = None, failed: str = "",
               now: float | None = None) -> None:
    """Record a probe of `host`: its cores and load (which ends a back-off), or `failed` (why it did not
    answer), which backs it off backoff_s()'s first, doubling per failure in a row up to its second. Shared
    by every project of this machine, so one unreachable host costs one probe timeout per back-off, not one
    per pick."""
    now = time.time() if now is None else now
    st = host_state(host)
    if failed:
        n, (first, most) = int(st.get("fails") or 0) + 1, backoff_s()
        st.update(fails=n, why=failed[:200], until=now + min(most, first * 2 ** (n - 1)))
    else:
        st = {"cores": cores, "load": load, "at": now}
    _save_state(host, st)


def backoff_s() -> tuple[float, float]:
    """checks.spill_backoff_s and checks.spill_backoff_max_s (TTP_CHECKS_SPILL_BACKOFF_S and _MAX_S, else the
    account's; default BACKOFF_S, BACKOFF_MAX_S): a host whose probe failed is not probed again for the
    first, doubling per failure in a row up to the second."""
    from .diskgate import _limit
    first = _limit("spill_backoff_s", BACKOFF_S)
    return first, max(first, _limit("spill_backoff_max_s", BACKOFF_MAX_S))


def clear_backoff(host: str) -> bool:
    """End `host`'s probe back-off (_note_host), as a check that ran there or a probe that answered shows it
    reachable: True when it had one."""
    st = host_state(host)
    if not st.get("fails"):
        return False
    _save_state(host, {k: v for k, v in st.items() if k not in ("fails", "why", "until")})
    return True


def _save_state(host: str, st: dict) -> None:
    if _DRY:
        return
    try:
        claim_dir().mkdir(parents=True, exist_ok=True)
        from . import project
        project.durable_write(_state_file(host), json.dumps(st), sync=False)
    except OSError:
        pass


def backed_off(host: str, now: float | None = None) -> str:
    """Why `host` is not probed now (its last probes failed: _note_host), else ""."""
    now = time.time() if now is None else now
    st = host_state(host)
    if not st.get("fails") or float(st.get("until") or 0) <= now:
        return ""
    from . import timefmt
    return (f"{st.get('why') or 'ssh cannot reach it'}; backing off after {st['fails']} failed probe(s), "
            f"next try at {timefmt.clock(now=float(st['until']))}")


def _run_cores(r: dict, cores: int) -> int:
    """The cores claim `r` takes on a host of `cores`: its test workers, else one run's (checklane.run_cores)."""
    from . import checklane
    return int(r.get("workers") or 0) or checklane.run_cores(None, cores or None)


def _pending_cores(host: str, cores: int, now: float | None = None) -> int:
    """The cores of this machine's live claims on `host` from the last hold_s: not in its 1-minute load yet. A
    claim leaves it when its run ends (Claim.close) or dies (holders: its lock is gone)."""
    now, hold = time.time() if now is None else now, hold_s()
    return sum(_run_cores(r, cores) for r in holders()
               if r.get("host") == host and now - float(r.get("since") or 0) < hold)


def used_share(host: str, recs: list | None = None, now: float | None = None) -> float:
    """How full `host` looks from here, 0 to 1 or more: its load at the last probe (if recent) plus the cores
    of this machine's claims there since, over its cores. pick tries the emptiest host first, so a share of
    runs follows each host's free cores and no one host takes them all. Unknown cores: its claims count."""
    now = time.time() if now is None else now
    recs = holders() if recs is None else recs
    st = host_state(host)
    cores = int(st.get("cores") or 0)
    ours = [r for r in recs if r.get("host") == host]
    if cores <= 0:
        return float(len(ours))
    at = float(st.get("at") or 0)
    fresh = now - at < 300 and st.get("load") is not None
    since = at - hold_s() if fresh else 0.0   # runs just before the probe may not show in its load yet
    load = float(st["load"]) if fresh else 0.0
    return (load + sum(_run_cores(r, cores) for r in ours if float(r.get("since") or 0) >= since)) / cores


def _inflight(alias: str) -> int:
    """This machine's claims on `alias` its last probe did not see running yet (_CHECKS_RUNNING): they take
    free slots there too."""
    ours = _ours(alias)
    running = _CHECKS_RUNNING.get(alias)
    return ours if running is None else max(0, ours - running)


def all_off(off: str) -> bool:
    """Whether OFF_ENV's value `off` keeps the checks off every spill host ("1"; "" or a host list: no)."""
    return off == "1"


def spill_off_add(off: str, host: str, fault: bool, env_cfg: dict | None = None, cfg: dict | None = None,
                  slow: bool = False, hang: str = "", busy: bool = False, tests_cmd: bool = False) -> str:
    """OFF_ENV's value after the checks did not pass on spill host `host`: `fault` when the host's own fault
    ended them (exit 75), else they failed or timed out there. `env_cfg`: they failed at import for want of a
    package (push.env_problem), a fault of the spill env config `env_cfg` (env_off), never of the host.
    `tests_cmd`: the failing check is the named tests' default command (testpick.named_run), whose env is
    ttp's own checks env, the same on every host: its env mark carries TESTS_MARK so no host is charged.
    A fault is marked with its time and the checks config `cfg` it ran under, so it expires (kept_off).
    `slow`: the copy of the tree there timed out (remotecheck.COPY_TIMEOUT), a fault kept off at once (kept_off):
    another full copy timeout on the same link would only add to the wait; the rerun goes elsewhere or here.
    `hang`: check command `hang` was stopped there by its silence limit (checkwall.Silent): marked per command
    (hang_mark), so the same command hanging on HANG_VERDICT_HOSTS hosts is the change's (hang_hosts).
    `busy`: its spill wrapper declined the run as busy (remotecheck.wrap_busy) or it gave way to a device job (remotecheck.yielded): kept off at once, never a fault."""
    mark = (f"env.{_env_key(env_cfg)}.{int(time.time())}" + (f".{TESTS_MARK}" if tests_cmd else "")
            if env_cfg is not None
            else BUSY if busy else SLOW if slow else hang_mark(hang) if hang else f"fault.{_env_key(cfg) if cfg is not None else ''}.{int(time.time())}" if fault else "fail")
    return ",".join([*(e for e in off.split(",") if e and e != "1"), f"{host}:{mark}"])


def fail_hosts(off: str) -> list[str]:
    """The spill hosts OFF_ENV's value `off` records the checks as failing on (a ":fail" mark: neither the
    host's own fault nor its env), in order, each once."""
    seen: list[str] = []
    for h, _, why in (e.rpartition(":") for e in off.split(",") if e and e != "1"):
        if (why == "fail" or why.startswith(HANG)) and h not in seen:
            seen.append(h)
    return seen


def hang_mark(check: str) -> str:
    """spill_off_add's mark of a host where check command `check` hung: HANG and a short hash of the command."""
    return HANG + hashlib.sha1(str(check).encode()).hexdigest()[:12]


def hang_hosts(off: str, check: str) -> list[str]:
    """The spill hosts OFF_ENV's value `off` records check command `check` as hung on (hang_mark), in order,
    each once: HANG_VERDICT_HOSTS of them make the hang the change's, never a host's."""
    mark, seen = hang_mark(check), []
    for h, _, why in (e.rpartition(":") for e in off.split(",") if e and e != "1"):
        if why == mark and h not in seen:
            seen.append(h)
    return seen


def _fault_counts(why: str, key: str | None, now: float) -> bool:
    """Whether the fault mark `why` still counts: under the checks config whose key is `key` (None: any; a
    mark with none recorded: any) and within FAULT_RETRY_S. A plain "fault" (an older run's mark) always does."""
    if why == "fault":
        return True
    if not why.startswith("fault."):
        return False
    _, k, at = (why.split(".") + ["", ""])[:3]
    return (key is None or not k or k == key) and at.isdigit() and now - int(at) <= FAULT_RETRY_S


def kept_off(off: str, cfg: dict | None = None, now: float | None = None) -> set[str]:
    """The spill hosts OFF_ENV's value `off` keeps a rerun off: each its checks failed on, and each whose own
    fault ended them HOST_FAULT_TRIES times under the checks config `cfg` has now (None: any) within the last
    FAULT_RETRY_S (once that config changes, a fixed checks.spill_wrap_cmd, or the time passes, it is tried
    again), and each its tree copy timed out on once (SLOW) or whose wrapper declined the run as busy (BUSY). An
    import failure keeps no host off (env_off)."""
    now = time.time() if now is None else now
    key = None if cfg is None else _env_key(cfg)
    seen = [e.rpartition(":") for e in off.split(",") if e and e != "1"]
    return {h for h, _, why in seen if not why.startswith("env.") and (
            why in ("fail", SLOW, BUSY) or why.startswith(HANG) or sum(1 for h2, _, w2 in seen if h2 == h and _fault_counts(w2, key, now)) >= HOST_FAULT_TRIES)}


def fails(state: Path, head: str, key: str) -> list[dict]:
    """The spill failures FAILS_FILE in project state `state` records for head `head` under the check commands
    whose hash is `key` (cli._commands_hash): {host, sig, env (the checks config key of an import failure, else
    ""), ts} each; one voided by its host's own fault (fail_void) is left out."""
    try:
        recs = json.loads((Path(state) / FAILS_FILE).read_text())
    except (OSError, ValueError):
        return []
    return [r for r in recs if isinstance(r, dict) and r.get("head") == head and r.get("key") == key
            and not r.get("void")] if isinstance(recs, list) else []


def fail_add(state: Path, head: str, key: str, host: str, sig: str, env_cfg: dict | None = None) -> None:
    """Record in FAILS_FILE that head `head`'s checks (`key`) failed on spill host `host` with `sig` (its failing
    ids or missing import); `env_cfg`: it failed at import under that checks config. Entries past FAILS_KEEP_S go."""
    path, now = Path(state) / FAILS_FILE, time.time()
    try:
        with open(path.with_name(path.name + ".lock"), "a") as lk:
            fcntl.flock(lk, fcntl.LOCK_EX)
            try:
                recs = json.loads(path.read_text())
            except (OSError, ValueError):
                recs = []
            recs = [r for r in (recs if isinstance(recs, list) else [])
                    if isinstance(r, dict) and now - float(r.get("ts") or 0) <= FAILS_KEEP_S]
            recs.append({"head": head, "key": key, "host": host, "sig": sig,
                         "env": _env_key(env_cfg) if env_cfg is not None else "", "ts": now})
            from . import project
            project.durable_write(path, json.dumps(recs[-500:]))
    except OSError:   # a record is a bound on reruns: never a reason for the checks run to fail
        pass


def fail_void(state: Path, host: str, now: float | None = None) -> int:
    """Spill host `host`'s own fault (exit 75) ended a run there: each failure FAILS_FILE records on that host
    in the last FAULT_VOIDS_S is marked void, so it no longer counts against its head (fails): that head may
    go back to the host once it is fit, and a workstation's verdict leaves it out. Returns how many it voided.
    Never raises."""
    path, now = Path(state) / FAILS_FILE, time.time() if now is None else now
    if not path.exists():
        return 0
    n = 0
    try:
        with open(path.with_name(path.name + ".lock"), "a") as lk:
            fcntl.flock(lk, fcntl.LOCK_EX)
            try:
                recs = json.loads(path.read_text())
            except (OSError, ValueError):
                return 0
            for r in recs if isinstance(recs, list) else []:
                if isinstance(r, dict) and r.get("host") == host and not r.get("void") \
                        and 0 <= now - float(r.get("ts") or 0) <= FAULT_VOIDS_S:
                    r["void"], n = f"host fault at {int(now)}", n + 1
            if n:
                from . import project
                project.durable_write(path, json.dumps(recs))
    except (OSError, ValueError, TypeError):   # a record is a bound on reruns: never a reason for the checks run to fail
        return 0
    return n


def fails_off(off: str, recs: list[dict], cfg: dict) -> str:
    """OFF_ENV's value `off` keeping a run off each spill host `recs` (fails) shows its head's checks failed on:
    an import failure only while the checks config `cfg` is the one it failed under (a fixed env is tried again)."""
    hosts = [r["host"] for r in recs if r.get("host") and (not r.get("env") or r["env"] == _env_key(cfg))]
    return ",".join([*(e for e in off.split(",") if e and e != "1"), *(f"{h}:fail" for h in dict.fromkeys(hosts))])


def env_rerun_spent(recs: list[dict], cfg: dict) -> bool:
    """Whether a head's checks already failed at import on a spill host under the checks config `cfg` (fails):
    an import failure reruns once per head on a spill host, so the next one runs on this machine."""
    return any(r.get("env") == _env_key(cfg) for r in recs)


def _env_key(cfg: dict | None) -> str:
    import hashlib
    checks = (cfg or {}).get("checks")
    return hashlib.sha1(json.dumps(checks if isinstance(checks, dict) else {}, sort_keys=True,
                                   default=str).encode()).hexdigest()[:10]


def env_off(off: str, cfg: dict, now: float | None = None) -> str:
    """Why OFF_ENV's value `off` keeps the checks off every spill host: they failed at import on
    ENV_FAULT_HOSTS times under the checks config `cfg` still has, in the last ENV_RETRY_S. One fault of
    the spill env config, told once; "" once that config changes or the time passes, when all are tried
    again. A failure of the named tests' default command is told as that command's own env problem
    (its checks env is ttp's, the same on every host), so no host is named."""
    now = time.time() if now is None else now
    hit, tests = _env_marks(off, _env_key(cfg), now)
    if len(hit) < ENV_FAULT_HOSTS:
        return ""
    if tests:
        return _env_why()
    return (f"the checks failed at import on spill hosts {', '.join(dict.fromkeys(hit))}: one fault of the spill hosts' checks "
            f"env (checks.spill_wrap_cmd or the pinned checks env), not of a host or the change; every spill "
            f"host is tried again once the checks config changes or in {ENV_RETRY_S // 60} min")


def _env_marks(off: str, key: str, now: float) -> tuple[list[str], bool]:
    """The hosts OFF_ENV's value `off` records an env-config import failure on under checks-config key `key`
    within ENV_RETRY_S, and whether any is the named tests' default command's own (TESTS_MARK)."""
    hit, tests = [], False
    for h, _, why in (e.rpartition(":") for e in off.split(",") if e and e != "1"):
        bits = why.split(".") if why.startswith("env.") else []
        _, k, at = (bits + ["", "", ""])[:3]
        if k == key and at.isdigit() and now - int(at) <= ENV_RETRY_S:
            hit.append(h)
            tests = tests or bits[3:] == [TESTS_MARK]
    return hit, tests


def _env_why() -> str:
    """env_off's and env_event's why for a failure of the named tests' default command: an env problem of
    that command, which runs in ttp's own checks env, the same on every host, so no host is named."""
    return ("the named tests' default command failed at import in the checks env it runs in, the same on "
            f"every spill host: an env problem of that command, not of a host or the change; set {TESTS_KEY} "
            f"to the pytest command the named tests run with; every spill host is tried again once the "
            f"checks config changes or in {ENV_RETRY_S // 60} min")


def env_event(db, off: str, cfg: dict) -> bool:
    """Raise one coordinator event when OFF_ENV's value `off` shows the spill env config fault (env_off): a
    checks config change that breaks every spilled run within minutes is told at once, once per config.
    A failure of the named tests' default command is told as that command's own env problem, no host's."""
    hit, tests = _env_marks(off, _env_key(cfg), time.time())
    if len(hit) < ENV_FAULT_HOSTS:
        return False
    why = _env_why() if tests else env_off(off, cfg)
    import sqlite3
    fp = f"checkspill:env:{_env_key(cfg)}" + (":tests" if tests else "")
    try:
        if db.q("SELECT 1 FROM events WHERE fingerprint=? LIMIT 1", (fp,)):
            return False
        from . import screen
        text = (f"Spilled checks are failing at import: {why}. Set {TESTS_KEY} to the pytest command "
                "the named tests run with: the default command runs in the checks env, which lacks what "
                "their conftest imports."
                if tests else
                f"Spilled checks are failing at import: {why}. Check what last changed the checks config "
                f"(checks.spill_wrap_cmd, the pinned checks env) and restore a working value.")
        db.x("INSERT INTO events(ts,source,kind,fingerprint,severity,text,status) VALUES(?,?,?,?,?,?,?)",
             (time.time(), "daemon", "observation", fp, "high", text,
              "muted" if screen.count_muted(db, "daemon", text, "high") else "queued"))
    except (OSError, sqlite3.Error):   # an event is a courtesy: never a reason for the checks run to fail
        return False
    return True


def _wrap_facts_open(hosts_: Any, condition: str) -> bool:
    """Whether each of `hosts_` has an active missing-wrapper fact for `condition` (false without one)."""
    if not condition:
        return False
    from . import machine_ledger
    try:
        return all(machine_ledger.condition_live(machine_ledger.wrapper_conditions(h).get(f"{h}:{condition}"))
                   for h in hosts_)
    except (OSError, AttributeError, TypeError, ValueError):
        return False


def wrap_refused(p, host: str, why: str, what: str = "", cfg: dict | None = None,
                 condition: str = "") -> bool:
    """Record that `host`'s spill wrapper refused this run, or is missing there, for `why` (remotecheck.wrap_fault),
    in WRAP_ENV. Once every host that refused it gave the one reason and WRAP_SAME_HOSTS of them (or every
    spill host listed, two or more) did, it is the wrapper's setting, not the hosts: one limit line and one coordinator event
    (once per checks config and reason) name that reason and checks.spill_wrap_cmd. Else the host's own limit
    line, unless `condition` (remotecheck.missing_condition: given only when the wrapper is missing) names this
    wrapper's active missing-wrapper fact on each host; the event is raised all the same. True when it is the setting.
    The run still goes on elsewhere or here, as for any host fault."""
    try:
        seen = json.loads(os.environ.get(WRAP_ENV) or "{}")
        seen = seen if isinstance(seen, dict) else {}
    except ValueError:
        seen = {}
    seen[host] = why
    os.environ[WRAP_ENV] = json.dumps(seen)
    listed = set(hosts(cfg)) if cfg is not None else set()
    if len(set(seen.values())) != 1 or len(seen) < 2 or not (len(seen) >= WRAP_SAME_HOSTS or listed <= set(seen)):
        if not _wrap_facts_open([host], condition):
            note_limit(p.name, f"spill host {host}: {why}; its checks run again on another host or here", what)
        return False   # this wrapper's active machine fact already reports it once, until the wrapper recovers
    said = (f"the spill wrapper refused these checks on every spill host they went to ({len(seen)}: "
            f"{', '.join(seen)}) for one reason: {why}. That is the wrapper's setting (checks.spill_wrap_cmd), "
            "not the hosts")
    if not _wrap_facts_open(seen, condition):   # else each host's active fact already shows in status
        note_limit(p.name, f"{said}; the checks run here or on another host", what)
    import hashlib
    import sqlite3
    fp = f"checkspill:wrap:{_env_key(cfg)}:{hashlib.sha1(why.encode()).hexdigest()[:8]}"
    try:
        if not p.db.q("SELECT 1 FROM events WHERE fingerprint=? LIMIT 1", (fp,)):
            from . import screen
            text = (f"Spilled checks never run: {said}. Check how checks.spill_wrap_cmd (or a check's own "
                    "spill_wrap_cmd) finds its wrapper on those hosts and fix the setting or the hosts.")
            p.db.x("INSERT INTO events(ts,source,kind,fingerprint,severity,text,status) VALUES(?,?,?,?,?,?,?)",
                   (time.time(), "daemon", "observation", fp, "high", text,
                    "muted" if screen.count_muted(p.db, "daemon", text, "high") else "queued"))
    except (OSError, sqlite3.Error, AttributeError):   # an event is a courtesy: never a reason for the run to fail
        pass
    return True


def _gate_hosts(p, cfg: dict, off: str, keep: set, mine: list, skipped: list[str]) -> list:
    """Each listed spill host as (alias, machine, host, why it cannot take the run before any probe,
    usable, device note, beside_device), in the spread order: hosts these checks did not fail on
    yet, then those not backed off, then the emptiest (its load and this machine's runs there over
    its cores: used_share), so runs follow free cores. A host the gate keeps out for a reason of
    its own is told in `skipped` with why."""
    now = time.time()
    tried = [e.rpartition(":")[0] for e in off.split(",")]
    gated = []   # (alias, machine, host, why before the probe, usable, dev, beside)
    for alias in sorted(hosts(cfg), key=lambda h: (h in tried, bool(backed_off(target(h)[1], now)),
                                                  used_share(target(h)[1], mine, now))):
        machine, host = target(alias)
        if alias in keep or host in keep:
            skipped.append(f"{alias} (these checks did not pass there in this run)")
            continue
        if why := quarantined(p, alias):
            skipped.append(f"{alias} ({why})")
            continue
        if down := down_why(host, move=not _DRY):
            skipped.append(f"{alias} ({down})")
            continue
        beside = beside_device(cfg, alias) or beside_machine(alias)   # the project or the machine lets checks run beside a device job
        why = allowed(p, cfg, alias)
        usable = not why   # past `allowed`, a skip is the host being busy unless it is out of reach
        why, dev = (why or backed_off(host, now) or route_down_why(alias, now) or busy_why(host, now)
                    or lock_busy(p, cfg, alias)), ""
        if not why:   # a live realtime stream on the box (occupancy.py): no check runs there, as on a busy host
            from . import occupancy
            why = occupancy.blocks_any([alias, machine or "", host or ""], "test", now)
        if not why and beside:
            dev = device_busy(p, cfg, host)
            _note_skip(host, "", p.name, own_only=True)   # this project's earlier skip no longer holds
        elif not why:
            why = device_busy(p, cfg, host)
            _note_skip(host, why, p.name)
        if not why and (why := pre_check(p, cfg, alias)):
            _note_skip(host, why, p.name)
        gated.append((alias, machine, host, why, usable, dev, beside))
    return gated


def _rank_hosts(p, cfg: dict, mine: list, gated: list) -> tuple[list, list]:
    """Every host the gate left open, probed at once (_probe_all) and each sized under its own
    limits (limits, runs_per_host, _size), ranked for the claim: the hosts that cannot take the
    run go first, only to be told as skipped; then the free ones, those running none of this
    project's checks first (a suite may serialize per host), then the most free slots less this
    machine's claims not yet running there (_inflight), then the most test workers it would get
    there (workers_why); ties keep the gate's spread order. Returns (the hosts in the order to
    try, the hosts that can take it)."""
    probed = _probe_all([(host, beside) for _, _, host, why, _, _, beside in gated if not why], p)
    per = runs_per_host(cfg)
    own = lambda host: sum(1 for r in mine if r.get("host") == host and r.get("project") == p.name)   # noqa: E731
    cands = []
    for i, (alias, machine, host, why, usable, dev, beside) in enumerate(gated):
        free, note, size, lim = 0, "", (0, ""), limits(cfg, alias)
        if not why:
            free, why, note = probed[host]
            if not why and "max_runs" in lim and (free := min(free, lim["max_runs"] - _ours(host))) <= 0:
                why = f"its max_runs {lim['max_runs']} of this machine's checks run there already"
            if not why and LOAD_LINE_KEY in lim:
                why = _line_why(host, lim)
            if not why and per and (n := own(host)) >= per:
                why = f"{n} of this project's checks run there already (checks.spill_runs_per_host {per})"
            if why.startswith(DEVICE_WHY):
                _note_skip(host, why, p.name)
            if note.startswith(DEVICE_WHY):
                dev, note = dev or note, ""
            if not why:
                size = _size(cfg, host)
        dev = dev[len(DEVICE_WHY):] if dev.startswith(DEVICE_WHY) else dev
        cands.append((alias, machine, host, why, usable, dev, free, note, size, i))
    first = [c for c in cands if not c[3]]
    order = [c for c in cands if c[3]] + sorted(first, key=lambda c: (own(c[2]) > 0, -(c[6] - _inflight(c[2])),
                                                                      -c[8][0], c[9]))
    return order, first


def pick(p, cfg: dict, tell, what: str = "", off: str = "", why_here: str = "") -> Claim | None:
    """The first spill host that is allowed, reachable and has a free slot, and that the project's pre-run hook
    (pre_check) lets the run go to, claimed; None when none is. One host of a machine with several (target) is
    probed, claimed and held by its own name, its machine's lock held too. Each host skipped is told with why.
    `off`: OFF_ENV's value, whose hosts (kept_off) are skipped. `why_here`: why the run tries them now (default:
    the slots here stayed busy). The claim's `workers` are sized to the host's idle cores at its probe less the
    workers this machine's runs were granted there in the last hold_s, under the host's reservation lock
    (<host>.reserve in claim_dir), which also skips a host near its cores by then (_near).
    LAST_BUSY lists after it the hosts skipped only as busy (a lock, a device job, the hook's "not now", full
    slots), never one not allowed, paused, kept off or out of reach (_OUT_OF_REACH)."""
    LAST_BUSY.clear()
    LAST_SKIPPED.clear()
    rec = {"project": p.name, "task": os.environ.get("TTP_TASK") or "", "run": os.environ.get("TTP_RUN_ID") or "",
           "pid": os.getpid(), "since": time.time(), "what": what[:300]}
    skipped, keep = [*(f"{h} (banned by the account's {NO_SPILL_KEY})" for h in banned_listed(cfg)),
                     *(f"{h} (tagged serving in the machines list)" for h in serving_listed(cfg)),
                     *(f"{h} (excluded by the project: delivery.{EXCLUDE_KEY})" for h in excluded_hosts(cfg))], kept_off(off, cfg)
    if env := env_off(off, cfg):
        tell(f"no spill host could take the checks, waiting here: {env}")
        LAST_SKIPPED[:] = [f"{alias} ({env})" for alias in hosts(cfg)]
        _note_pick(p.name, "", LAST_SKIPPED)
        return None
    mine = holders()
    order, first = _rank_hosts(p, cfg, mine, _gate_hosts(p, cfg, off, keep, mine, skipped))
    for alias, machine, host, why, usable, dev, free, note, size, _ in order:
        got = None
        if not why:
            # The probe may be seconds old and other runs here may have been granted this host since: under its
            # reservation lock the run checks its load again with their workers, sizes its own from what they
            # leave and writes them in its claim (_pending_cores reads it), so runs starting together add up.
            with util.flocked(claim_dir() / f"{host}.reserve"):   # shared by every project here
                lim = limits(cfg, alias)
                why = _line_why(host, lim)
                if not why:
                    size = _size(cfg, host)
                    if jobs := lim.get("jobs"):   # the host entry's own test workers, not its idle cores
                        size = jobs, f"{jobs} test worker(s), its jobs setting"
                    got = _claim(host, free, {**rec, "host": host, "since": time.time(),
                                              **({"beside": dev[:300]} if dev else {}),
                                              **({"workers": size[0]} if size[0] else {})})   # its cores (_run_cores)
        if got is not None:
            share = beside_machine(alias) or holds_late(cfg, alias)   # no hold of the machine lock at pick: a device holder never
            #   waits on this run; a device-tagged box's lock is held for the suite's run only (box_run_hold)
            got.lock = None if share else _take_hold(p, cfg, machine, what)
            if got.lock is None and not share:
                got.close()
                skipped.append(f"{alias} (busy: its lock was taken just now)")
                LAST_BUSY.append(alias)
                continue
            got.workers, sized = size
            note_here(p.name, "")   # this run is on a spill host now: no reason to show it here
            more = [c[0] for c in first if c[0] != alias]
            tell(f"spilling to {alias}: "
                 + (why_here or f"the slots here stayed busy for {after_s(cfg):g} s")
                 + f" ({_source(cfg, alias)}); the checks run there on a copy of the commit"
                 + (f" with {sized}" if sized else "")
                 + (f"; the most free of {len(more) + 1} usable spill hosts" if more else "")
                 + (f"; {note}, so its device locks alone decided" if note else "")
                 + (f"; beside a device job (checks.{BESIDE_KEY} lists it): {dev}" if dev else "")
                 + (f"; skipped: {'; '.join(skipped)}" if skipped else ""))
            note_limit(p.name, f"spill host {alias}: {sized}", what)
            _note_pick(p.name, alias, skipped)
            return got
        if usable and not why.startswith(_OUT_OF_REACH):
            LAST_BUSY.append(alias)
        skipped.append(f"{alias} ({why or 'this machine holds its free slots'}"
                       + (f"; {note}" if note else "") + ")")
    if skipped:
        skipped = ordered_refusals(skipped)
        cap, rule = local_ceiling(cfg)
        held = (f"; the 1-min load ceiling here while a spill host is up but busy: {rule}"
                if cap else "")
        tell("no spill host could take the checks, waiting here: " + "; ".join(skipped) + held)
        note_here(p.name, "no spill host could take them: " + "; ".join(skipped) + held, what)
    LAST_SKIPPED[:] = skipped
    _note_pick(p.name, "", skipped)
    return None


def free_now(p, cfg: dict) -> tuple[bool, str]:
    """`ttp checks --spill-free`: (True, which host) when a spill host could take a run now, through pick's gate
    and ranking (_gate_hosts, _rank_hosts) and the hosts OFF_ENV keeps a run off (kept_off, env_off), else (False,
    why each was skipped). It claims nothing and records nothing (_DRY): no skip note, no probe state."""
    global _DRY
    if not hosts(cfg):
        return False, "no spill hosts are set"
    off = os.environ.get(OFF_ENV, "")
    if all_off(off):
        return False, f"no spill host could take a run now: {OFF_ENV}=1 keeps every run off them"
    if env := env_off(off, cfg):
        return False, f"no spill host could take a run now: {env}"
    skipped: list[str] = []
    _DRY = True
    try:
        mine = holders()
        order, first = _rank_hosts(p, cfg, mine, _gate_hosts(p, cfg, off, kept_off(off, cfg), mine, skipped))
    finally:
        _DRY = False
    if first:
        return True, f"spill host {first[0][0]} could take a run now"
    return False, "no spill host could take a run now: " + "; ".join(
        skipped + [f"{c[0]} ({c[3]})" for c in order if c[3]])


def _pick_file(project_name: str) -> Path:
    return claim_dir().parent / "spill-picks" / f"{re.sub(r'[^A-Za-z0-9_.-]', '_', project_name)}.json"


def _note_pick(project_name: str, took: str, skipped: list[str]) -> None:
    """Record the project's last pick: the host it took ("" none) and each host skipped with why (pick_lines)."""
    f = _pick_file(project_name)
    try:
        f.parent.mkdir(parents=True, exist_ok=True)
        from . import project
        project.durable_write(f, json.dumps({"at": time.time(), "took": took,
                                             "skipped": [w[:300] for w in skipped]}), sync=False)
    except OSError:
        pass


def _last_pick(project_name: str, now: float) -> dict:
    """The project's last spill pick (_note_pick) when it was in the last SKIP_SHOW_S, else {}."""
    try:
        r = json.loads(_pick_file(project_name).read_text() or "{}")
        return r if now - float(r.get("at") or 0) <= SKIP_SHOW_S else {}
    except (OSError, ValueError, TypeError, AttributeError):
        return {}


def pick_lines(project_name: str, now: float | None = None) -> list[str]:
    """`ttp checks status` lines: the project's last spill pick in the last SKIP_SHOW_S, and each host it
    skipped with why."""
    now = time.time() if now is None else now
    if not (r := _last_pick(project_name, now)):
        return []
    ago = f"{max(0, int((now - float(r.get('at') or 0)) // 60))} min ago"
    return ([f"last spill pick ({ago}) took {r['took']}" if r.get("took")
             else f"last spill pick ({ago}) found no spill host with room"]
            + [f"  spill host {w.partition(' (')[0]} took no run: {w.partition(' (')[2].removesuffix(')')}"
               for w in r.get("skipped") or []])


STAY_KV = "spill_stay_local"   # kv: the last STAY_KEEP runs that started here beside spill hosts with room (stay_local)
STAY_KEEP = 20
STAY_EVERY_S = 3600   # at most one coordinator event per project in this time (stay_local)


def _spill_room(p, cfg: dict, alias: str, now: float) -> bool:
    """Whether spill host `alias` has room for a check of the project by what this machine last learned of it
    (host_state, no probe): the account lets it take checks (allowed, but for the project's own exclusion), it is
    reachable, and its last-read load is under load_near() x its cores, read within SKIP_SHOW_S."""
    delivery = {k: v for k, v in ((cfg or {}).get("delivery") or {}).items() if k != EXCLUDE_KEY}
    _, host = target(alias)
    st = host_state(host)
    cores, load = int(st.get("cores") or 0), st.get("load")
    return (not allowed(p, {**(cfg or {}), "delivery": delivery}, alias) and not backed_off(host, now)
            and not route_down_why(alias, now) and not down_why(host, now, move=False)
            and now - float(st.get("at") or 0) <= SKIP_SHOW_S and load is not None
            and cores > 0 and not _near(cores, load, load))


def _stay_fixes(project_name: str, why: dict[str, str]) -> str:
    """The text of stay_local's event after its hosts: the setting to change for each reason the project's own
    settings give (a host's reason from the pick, or the project's own list or exclusions), else ''."""
    fix = []
    for h, w in why.items():
        if "excluded by the project" in w:
            fix.append(f"{h}: drop it from delivery.{EXCLUDE_KEY} (ttp config {project_name} delivery.{EXCLUDE_KEY} ...)")
        elif "install off" in w:
            fix.append(f"{h}: ttp config {project_name} checks.{INSTALL_KEY} true")
        elif "pre-run hook" in w:
            fix.append(f"{h}: fix or loosen checks.{PRE_KEY} (its own reason above)")
        elif "own spill list is empty" in w:
            fix.append(f"{h}: add it to delivery.checks_spill_hosts (ttp config {project_name} delivery.checks_spill_hosts ...)")
    return ". To use them: " + "; ".join(fix) + "." if fix else "."


def stay_local(p, cfg: dict, now: float | None = None, here: str = "", since: float = 0.0) -> dict[str, str]:
    """A `ttp checks` run of the project starts here. While this machine's CPU demand is at or above its cores and a
    spill host in the project's list or the account's pool has room (_room), records why each such host took none of
    the runs (its reason in the project's last pick if made at or after `since`, else why the project's settings
    leave it out, else `here`: why this run may not spill) under STAY_KV, and raises one coordinator event per
    STAY_EVERY_S naming them. Returns {host: why}; {} when nothing is told. Never raises."""
    now = time.time() if now is None else now
    try:
        from . import checkcap
        cores = checkcap.cores()
        if cores <= 0 or (demand := checkcap.cpu_demand()) < cores:
            return {}
        room = [h for h in dict.fromkeys([*_raw_listed(cfg), *account_hosts()]) if _spill_room(p, cfg, h, now)]
        if not room:
            return {}
        last = _last_pick(p.name, now)
        picked = {w.partition(" (")[0]: w.partition(" (")[2].removesuffix(")")
                  for w in (last.get("skipped") or [] if float(last.get("at") or 0) >= since else [])}
        listed, why = set(hosts(cfg)), {}
        for h in room:
            why[h] = (picked.get(h) or allowed(p, cfg, h)
                      or (here or "a free slot here let the run start before any spill host was asked" if h in listed
                          else "the project's own spill list is empty, which keeps its checks here"))[:300]
        fp = f"checkspill:stay-local:{p.name}"
        with p.db.tx():
            doc = p.db.kv(STAY_KV, {}) or {}
            runs = [r for r in (doc.get("runs") if isinstance(doc, dict) else None) or [] if isinstance(r, dict)]
            runs.append({"at": now, "task": os.environ.get("TTP_TASK") or "", "run": os.environ.get("TTP_RUN_ID") or "",
                         "demand": round(demand, 1), "cores": cores, "hosts": why})
            p.db.set_kv(STAY_KV, {"runs": runs[-STAY_KEEP:]})
            if not p.db.q("SELECT 1 FROM events WHERE fingerprint=? AND ts>? LIMIT 1", (fp, now - STAY_EVERY_S)):
                _event(p.db, now, fp, "normal",
                       f"Checks of this project start on this machine at CPU demand {demand:.0f} of {cores} cores while "
                       f"{len(why)} spill host(s) have room: " + "; ".join(f"{h} ({w})" for h, w in why.items())
                       + _stay_fixes(p.name, why))
        return why
    except Exception:   # a note for the coordinator never stops a checks run
        return {}


def _claim_held(path: Path) -> bool:
    """Whether a run still holds claim file `path` (its flock, _claim). A record a killed run left (a crash or a
    reboot: its flock went with it) is no claim, even when its pid was reused or cannot be judged; such
    records counted as this machine's runs there shrank a spilled run to one test worker (workers)."""
    try:
        with open(path) as f:
            try:
                fcntl.flock(f, fcntl.LOCK_SH | fcntl.LOCK_NB)
            except OSError:
                return True
            fcntl.flock(f, fcntl.LOCK_UN)
            return False
    except OSError:
        return False


def holders(project_name: str | None = None) -> list[dict]:
    """The live claims on spill hosts (of `project_name`'s runs when given): a held claim file (_claim_held) whose pid
    is not known dead. Read only."""
    out = []
    for f in sorted(claim_dir().glob("*.json")) if claim_dir().is_dir() else []:
        try:
            r = json.loads(f.read_text() or "{}")
        except (OSError, ValueError):
            continue
        if isinstance(r, dict) and r.get("host") and _alive(r.get("pid")) and _claim_held(f) \
                and (project_name is None or r.get("project") == project_name):
            out.append(r)
    return out


def status_lines(project_name: str, now: float | None = None) -> list[str]:
    """`ttp status --verbose` lines: this project's checks running on a spill host."""
    from .liveness import pid_state, UNKNOWN, FOREIGN
    now = time.time() if now is None else now
    out = []
    here = {(h.get("pid"), h.get("host")) for h in here_records(project_name)}   # a run that left its claimed host: here_lines says so
    for r in holders(project_name):
        if (r.get("pid"), r.get("host")) in here:
            continue
        who = f"task #{r['task']}" if r.get("task") else f"pid {r.get('pid')}"
        mins = max(0, int((now - float(r.get("since") or now)) // 60))
        out.append(f"checks of {who} running on spill host {r['host']} for {mins} min"
                   + (f": {r['what']}" if r.get("what") else "")
                   + (f" (beside a device job, checks.{BESIDE_KEY}: {r['beside']})" if r.get("beside") else "")
                   + (f" (claim's pid {r.get('pid')}: {FOREIGN})" if pid_state(r.get("pid")) == UNKNOWN else ""))
    return out


def here_dir() -> Path:
    from . import checkcap
    return checkcap.slot_dir() / "spill-here"


def note_here(project_name: str, why: str, what: str = "", host: str = "", check: str = "") -> None:
    """Record why this process's check `what` runs on the project host, not a spill host (here_lines shows it
    while the process lives); "" clears it. One record per process, or per `check` when given, so two checks of
    one run falling back at once keep their own. `host`: the first spill host whose claim stays held (status_lines
    still shows that claim there). Records of dead processes go at each write. Never raises."""
    d = here_dir()
    try:
        for g in d.glob("*.json") if d.is_dir() else []:
            pid = g.stem.split("-", 1)[0]
            if pid != str(os.getpid()) and pid.isdigit() and not _alive(int(pid)):
                g.unlink(missing_ok=True)
        f = d / (f"{os.getpid()}-{hashlib.sha1(check.encode()).hexdigest()[:12]}.json" if check else f"{os.getpid()}.json")
        if not why:
            f.unlink(missing_ok=True)
            return
        d.mkdir(parents=True, exist_ok=True)
        from . import project
        project.durable_write(f, json.dumps({"project": project_name, "task": os.environ.get("TTP_TASK") or "",
                                             "pid": os.getpid(), "why": why[:300], "what": what[:200],
                                             "host": host, "at": time.time()}), sync=False)
    except OSError:
        pass


def limit_dir() -> Path:
    from . import checkcap
    return checkcap.slot_dir() / "limits"


def note_limit(project_name: str, line: str, what: str = "") -> None:
    """Record the limit that slows or holds this process's checks run now (its name, value and setting, as its
    checks log says it): limit_lines shows it in `ttp status` and the web app's checks view while the process
    lives; "" clears it. Records of dead processes go at each write. Never raises."""
    d = limit_dir()
    try:
        for g in d.glob("*.json") if d.is_dir() else []:
            if g.stem != str(os.getpid()) and g.stem.isdigit() and not _alive(int(g.stem)):
                g.unlink(missing_ok=True)
        f = d / f"{os.getpid()}.json"
        if not line:
            f.unlink(missing_ok=True)
            return
        d.mkdir(parents=True, exist_ok=True)
        from . import project
        project.durable_write(f, json.dumps({"project": project_name, "task": os.environ.get("TTP_TASK") or "",
                                             "pid": os.getpid(), "why": line[:400], "what": what[:200],
                                             "at": time.time()}), sync=False)
    except OSError:
        pass


def limit_lines(project_name: str) -> list[str]:
    """The project's live checks limits and its active missing-wrapper facts, in status and the checks view."""
    out = []
    from . import machine_ledger
    try:
        facts = sorted(machine_ledger.conditions().items())
    except (OSError, AttributeError):
        facts = []
    for key, fact in facts:
        try:
            if not isinstance(fact, dict) or not str(fact.get("condition") or "").startswith(machine_ledger.WRAP_MISSING) \
                    or project_name not in (fact.get("seen_by") or []) or not machine_ledger.condition_live(fact):
                continue
            host, text = str(fact.get("alias") or ""), str(fact.get("text") or "")
            if host and text:
                out.append(f"spill host {host}: {text}; fix checks.spill_wrap_cmd "
                           "(or the check's own spill_wrap_cmd)")
        except (OSError, AttributeError, TypeError, ValueError):
            continue
    for f in sorted(limit_dir().glob("*.json")) if limit_dir().is_dir() else []:
        try:
            r = json.loads(f.read_text() or "{}")
        except (OSError, ValueError):
            continue
        if isinstance(r, dict) and r.get("project") == project_name and r.get("why") and _alive(r.get("pid")):
            who = f"task #{r['task']}" if r.get("task") else f"pid {r.get('pid')}"
            out.append(f"checks of {who} limited: {r['why']}")
    return out


def here_records(project_name: str) -> list[dict]:
    """The live note_here records of `project_name`'s runs. Read only."""
    out = []
    for f in sorted(here_dir().glob("*.json")) if here_dir().is_dir() else []:
        try:
            r = json.loads(f.read_text() or "{}")
        except (OSError, ValueError):
            continue
        if isinstance(r, dict) and r.get("project") == project_name and r.get("why") and _alive(r.get("pid")):
            out.append(r)
    return out


def here_lines(project_name: str) -> list[str]:
    """`ttp checks status` lines: each of this project's runs that stays on the project host, and why."""
    out = []
    for r in here_records(project_name):
        who = f"task #{r['task']}" if r.get("task") else f"pid {r.get('pid')}"
        out.append(f"checks of {who} run on the project host: {r['why']}" + (f" ({r['what']})" if r.get("what") else ""))
    return out


def policy_why(cfg: dict, off: str, held: bool = False) -> str:
    """Why spill policy keeps a run here before host eligibility or availability is considered. A run the
    load guard `held` here (testslots.load_spill) is not kept here by spill first being off."""
    return ("spill first is off (delivery." + FIRST_KEY + ")" if not (held or first(cfg)) else
            "kept off every spill host" if all_off(off) else "")


def spill_run(p, cfg: dict, cmds: list, tell, what: str = "", off: str = "", why_here: str = "",
              held: bool = False) -> tuple[Any, list]:
    """For a run that takes no `ttp checks` slot here (the push batch's suite, an after-landing suite):
    (claim, `cmds`) with each check that may spill sent to the spill host checkspill.pick claimed, sized to its
    worker grant (cli._spill_to, as `ttp checks` spills), the rest here; (None, `cmds`) when it stays here,
    with why recorded (note_here). Tried only with spill hosts set and spill first on (first); `off` as pick's.
    The caller closes the claim once the run ends. `held`: the load guard holds the run here (policy_why)."""
    if not hosts(cfg):
        return None, cmds
    LAST_BUSY.clear()   # until a pick below: an earlier run's busy hosts are not this run's (hold_here)
    why = policy_why(cfg, off, held) or here_why(cmds, cfg)
    if why:
        note_here(p.name, why, what)
        return None, cmds
    claim = pick(p, cfg, tell, what, off, why_here or f"spill first (delivery.{FIRST_KEY}): the project host "
                                                       "keeps only checks that cannot spill")
    if claim is None:
        return None, cmds
    from .cli import _spill_to
    got = [_unspilled(c, was) for c, was in zip(_spill_to(cmds, claim.host, cfg, claim.workers), cmds)]
    for c in got:   # each check's start checks the host is still on the project's list (off_list)
        if getattr(c, "spill_host", "") == claim.host:
            c.spill_project = str(p.base)
    return claim, got


def _unspilled(c: Any, was: Any) -> Any:
    """`c` (spilled from `was`) remembering `was`, so a spill host's fault reruns the check elsewhere."""
    if getattr(c, "spilled", False):
        c.was = was
    return c


# Quarantine of a spill host whose own environment fails runs: model-free, per project.
STRIKES_KV = "checks_spill_strikes"   # project state: each spill host's strikes, recent spilled failures, quarantines
QUARANTINE_KEY = "spill_quarantine_after"   # checks.spill_quarantine_after: strikes in a row that take a host off
QUARANTINE_AFTER = 3
QUARANTINE_MAX_S = 7 * 86400   # a quarantine's backstop end, if no known-good run (known_good) has passed by then
KNOWN_GOOD_DIR = "spill-known-good"   # under the project's state: each quarantined host's known-good run
KNOWN_GOOD_RETRY_S = 3600   # a known-good run that failed there starts again after this; a refused one (exit 75) at once
CONFIG_WINDOW_S = 3600   # one failure on CONFIG_FAULT_HOSTS hosts within this, no spilled pass between: a config fault
CONFIG_FAULT_HOSTS = 2
FAILS_KEPT = 100


RUNS_KEY = "spill_runs_per_host"   # checks.spill_runs_per_host: this project's checks one spill host takes at once


def runs_per_host_of(v: Any) -> int:
    """checks.spill_runs_per_host as set: a whole number from 1, else ValueError."""
    why = "checks.spill_runs_per_host is a whole number of runs, 1 or more"
    try:
        n = int(str(v).strip())
    except ValueError:
        raise ValueError(why) from None
    if n < 1 or isinstance(v, bool) or isinstance(v, float) and v != n:
        raise ValueError(why)
    return n


def runs_per_host(cfg: dict | None) -> int:
    """checks.spill_runs_per_host: at most this many of the project's checks run on one spill host at once (a
    suite that serializes per host waits there otherwise); unset or malformed: 0, no limit."""
    checks = (cfg or {}).get("checks")
    v = checks.get(RUNS_KEY) if isinstance(checks, dict) else None
    try:
        return runs_per_host_of(v) if v is not None else 0
    except ValueError:
        return 0


def quarantine_after_of(v: Any) -> int:
    """checks.spill_quarantine_after as set: a whole number from 1, else ValueError."""
    try:
        n = int(str(v).strip())
    except ValueError:
        raise ValueError("checks.spill_quarantine_after is a whole number of strikes, 1 or more") from None
    if n < 1 or isinstance(v, bool) or isinstance(v, float) and v != n:
        raise ValueError("checks.spill_quarantine_after is a whole number of strikes, 1 or more")
    return n


def quarantine_after(cfg: dict | None) -> int:
    """checks.spill_quarantine_after; unset or malformed: QUARANTINE_AFTER."""
    checks = (cfg or {}).get("checks")
    v = checks.get(QUARANTINE_KEY) if isinstance(checks, dict) else None
    try:
        return quarantine_after_of(v) if v is not None else QUARANTINE_AFTER
    except ValueError:
        return QUARANTINE_AFTER


def _strikes(db) -> dict:
    doc = db.kv(STRIKES_KV, {}) or {}
    doc = doc if isinstance(doc, dict) else {}
    doc["hosts"] = {k: v for k, v in (doc.get("hosts") or {}).items() if isinstance(v, dict)} \
        if isinstance(doc.get("hosts"), dict) else {}
    return doc


def _event(db, now: float, fp: str, severity: str, text: str) -> None:
    """A spill host observation (source checks): stored muted, and counted there, when an observation mute covers it."""
    from . import screen
    status = "muted" if screen.count_muted(db, "checks", text, severity, now) else "queued"
    db.x("INSERT INTO events(ts,source,kind,fingerprint,severity,text,status) VALUES(?,?,?,?,?,?,?)",
         (now, "checks", "observation", fp, severity, text, status))


def strike_fail(p, host: str, head: str, sig: str, now: float | None = None) -> None:
    """A spilled run of `head` failed on `host` (no host fault, no timeout) with failure signature `sig`
    (remotecheck.fail_sig): kept until `head` passes elsewhere (strike_settle). Never raises."""
    now = time.time() if now is None else now
    try:
        with p.db.tx():
            doc = _strikes(p.db)
            doc["fails"] = [*(f for f in doc.get("fails") or [] if isinstance(f, dict)),
                            {"host": host, "head": head, "sig": (sig or "")[:200], "at": now}][-FAILS_KEPT:]
            p.db.set_kv(STRIKES_KV, doc)
    except Exception:   # a strike never stops the rerun
        pass


def strike_settle(p, cfg: dict | None, head: str, passed_on: str = "", now: float | None = None) -> list[str]:
    """`head` passed (on spill host `passed_on`, else here). `passed_on`'s strikes reset. Each spill host whose
    run of `head` failed (strike_fail) takes a strike, unless that failure's signature hit CONFIG_FAULT_HOSTS
    hosts within CONFIG_WINDOW_S with no spilled pass between: a project-wide config fault (one fault, no
    strike, those hosts' strikes reset, and a host quarantined earlier for that signature lifted); a bare
    `exit <rc>` signature never matches (remotecheck.shared_sig). A host at quarantine_after strikes in a row is
    quarantined (pick skips it), with one event and a machine ledger entry whose until-probe (known_good) lifts it
    once a known-good run passes there, QUARANTINE_MAX_S at the latest (its auto-undo).
    Returns the hosts quarantined now. Never raises."""
    now = time.time() if now is None else now
    took, after, freed = [], quarantine_after(cfg), set()
    try:
        with p.db.tx():
            doc = _strikes(p.db)
            hosts = doc.setdefault("hosts", {})
            if passed_on:
                hosts.setdefault(passed_on, {})["n"] = 0
                doc["pass_at"] = now
            fails = [f for f in doc.get("fails") or [] if isinstance(f, dict) and f.get("host")]
            since = max(now - CONFIG_WINDOW_S, float(doc.get("pass_at") or 0))
            seen = {k: v for k, v in (doc.get("incidents") or {}).items() if now - float(v or 0) < CONFIG_WINDOW_S}
            for f in fails:
                if f.get("head") != head or f.get("settled"):
                    continue
                f["settled"] = now
                if f["host"] == passed_on:   # failed, then passed on the same host: no strike either way
                    continue
                sig = str(f.get("sig") or "")
                same = {g["host"] for g in fails if g.get("sig") == sig and float(g.get("at") or 0) >= since}
                if remotecheck.shared_sig(sig) and len(same) >= CONFIG_FAULT_HOSTS:
                    for h in same:
                        hosts.setdefault(h, {})["n"] = 0
                    # A host quarantined earlier for this failure was never at fault: it comes back.
                    freed.update(k for k, v in hosts.items() if (v.get("off") or {}).get("sig") == sig)
                    # One fault, one event: env_event's fingerprint (a spill env fault already told for this
                    # checks config is not told again).
                    fp = f"checkspill:env:{_env_key(cfg)}"
                    if sig not in seen and not p.db.q("SELECT 1 FROM events WHERE fingerprint=? LIMIT 1", (fp,)):
                        seen[sig] = now
                        _event(p.db, now, fp, "high",
                               f"Spill config fault: spilled checks failed the same way on {len(same)} spill hosts "
                               f"({', '.join(sorted(same))}: {sig or 'no error line'}) and passed on this machine, "
                               "so the fault is the project's spill setup (checks.spill_wrap_cmd, its env), not the "
                               "hosts: no host is quarantined. Fix the setting; the reruns here keep the verdicts right.")
                    continue
                h = hosts.setdefault(f["host"], {})
                h["n"] = int(h.get("n") or 0) + 1
                if h["n"] >= after and float((h.get("off") or {}).get("until") or 0) <= now:
                    h["off"] = {"since": now, "until": now + QUARANTINE_MAX_S, "n": h["n"], "sig": sig}
                    took.append(f["host"])
                    _event(p.db, now, f"spill-quarantine:{f['host']}:{now:.0f}", "normal",
                           f"Spill host {f['host']} quarantined: {h['n']} spilled runs in a row failed there and "
                           f"passed elsewhere (last: {sig or 'no error line'}); its checks run elsewhere until a "
                           f"known-good run of the base passes there (`ttp checks --spill-probe {f['host']}`, "
                           f"its machine ledger entry's until-probe) or `ttp checks --spill-back {f['host']}`.")
            doc.update(fails=fails[-FAILS_KEPT:], incidents=seen)
            p.db.set_kv(STRIKES_KV, doc)
    except Exception:
        return []
    for host in sorted(freed - set(took)):
        try:
            lift(p, host, now)
        except Exception:
            pass
    from . import machine_ledger
    for host in took:   # the ledger's file lock, outside the db transaction
        try:
            c = machine_ledger.add_change(
                host, f"spill host quarantined for {p.name}'s checks: its spilled runs fail where they pass "
                      "elsewhere", f"ttp checks --spill-back {host}", p.name, expires=now + QUARANTINE_MAX_S,
                until_probe=f"ttp checks --spill-probe {shlex.quote(host)} || exit 1", auto_undo=True,
                queue=p.state, extra={"kind": "spill_quarantine"})
            with p.db.tx():
                doc = _strikes(p.db)
                if (off := doc["hosts"].get(host, {}).get("off")) is not None:
                    off["change"] = c.get("id")
                    p.db.set_kv(STRIKES_KV, doc)
        except Exception:   # not in the machines list, the ledger unwritable: known_good and the end still hold
            pass
    return took


def no_install_off(project_dir: str, alias: str, now: float | None = None) -> None:
    """Take `alias` off the spill pool of the project at `project_dir` for DOWN_RETRY_S: a spilled check found
    no ready checks env there and checks.spill_install is off. Only this project; ends like any quarantine."""
    from .project import Project
    now = time.time() if now is None else now
    try:
        p = Project(project_dir)
        with p.db.tx():
            doc = _strikes(p.db)
            h = doc["hosts"].setdefault(alias, {})
            if isinstance(h.get("off"), dict) and float(h["off"].get("until") or 0) > now:
                return   # a quarantine already holds it (its ledger entry, its probe): never shortened here
            h["off"] = {"kind": "no-install", "since": now, "until": now + DOWN_RETRY_S, "n": 0}
            p.db.set_kv(STRIKES_KV, doc)
    except Exception:   # no project there, its db unwritable: the fault itself still says why
        pass


def quarantined(p, alias: str, now: float | None = None) -> str:
    """Why `alias` is quarantined for project `p`'s checks ("" when it is not). A quarantine past its end
    ends here as lift ends one (its event, its strikes reset), ledger entry or not; a health one ends only on a
    passing health check (spillhealth.apply)."""
    from . import timefmt
    now = time.time() if now is None else now
    try:
        off = _strikes(p.db)["hosts"].get(alias, {}).get("off")
        if not off:
            return ""
        if float(off.get("until") or 0) <= now and off.get("kind") != "health":
            _DRY or lift(p, alias, now, severity="" if off.get("kind") == "no-install" else "normal")   # retried quietly
            return ""
    except Exception:
        return ""
    if off.get("kind") == "health":   # spillhealth: back once its health check passes
        return f"quarantined: its health check failed ({off.get('why')}); back once it passes, or with `ttp checks --spill-back {alias}`"
    if off.get("kind") == "no-install":
        from .runnerenv import NO_INSTALL
        return f"{NO_INSTALL}; tried again at {timefmt.clock(now=float(off['until']))}"
    return (f"quarantined: {off.get('n')} spilled runs in a row failed there and passed elsewhere; back once a "
            f"known-good run of the base passes there (`ttp checks --spill-probe {alias}`) or with "
            f"`ttp checks --spill-back {alias}`, at the latest {timefmt.clock(now=float(off['until']))}")


def lift(p, alias: str, now: float | None = None, severity: str = "normal") -> bool:
    """`ttp checks --spill-back <alias>`: end `alias`'s quarantine (one event at `severity`, none when it is "";
    its ledger entry closed) and its strikes. True when it was quarantined. Safe to run twice."""
    now = time.time() if now is None else now
    with p.db.tx():
        doc = _strikes(p.db)
        h = doc["hosts"].get(alias)
        off = h.pop("off", None) if isinstance(h, dict) else None
        if not isinstance(h, dict):
            return False
        off = off if isinstance(off, dict) else None
        h["n"] = 0
        p.db.set_kv(STRIKES_KV, doc)
        if off and severity:
            _event(p.db, now, f"spill-back:{alias}:{now:.0f}", severity,
                   f"Spill host {alias} is back in {p.name}'s spill pool (its quarantine ended).")
    if off and off.get("change"):
        from . import machine_ledger
        try:
            machine_ledger.close_change(int(off["change"]), "spill host back", p.name, now, queue=p.state)
        except (ValueError, OSError):   # closed already (by hand, or by the auto-undo running this)
            pass
    return bool(off)


def _known_good_rc(p, alias: str) -> Path:
    return Path(p.state) / KNOWN_GOOD_DIR / re.sub(r"[^A-Za-z0-9_.-]", "_", alias) / "known-good.rc"


def known_good(p, cfg: dict | None, alias: str, now: float | None = None) -> tuple[int, str]:
    """`ttp checks --spill-probe <alias>`, the until-probe of a quarantine's ledger entry, run by the daemon
    on its probe timer: (exit, what it found). The known-good run is the push branch tip's spillable checks,
    run detached on `alias` behind its spill wrapper (the probe's own time limit is far shorter than a
    suite). Passed: the host is lifted (lift), exit 0. Running: exit 1. Refused there (exit 75, a busy host
    or a host fault): started again now, no strike. Failed: started again after KNOWN_GOOD_RETRY_S.
    Not quarantined: exit 0, once a probe answers if its probes were backing off (backed_off)."""
    from . import detach
    now = time.time() if now is None else now
    off = _strikes(p.db)["hosts"].get(alias, {}).get("off")
    if not isinstance(off, dict):
        if not backed_off(host := target(alias)[1], now):
            return 0, "not quarantined"
        _, why, _ = probe(host, beside_device=True, p=p)   # an answer ends its back-off (_note_host), a device job too
        if host_state(host).get("fails"):
            return 1, f"not quarantined; still backed off: {why}"
        return 0, "not quarantined; it answered, so its probe back-off ended"
    rc = _known_good_rc(p, alias)
    if off.get("probe"):
        st, code = detach.state(rc)
        if st in ("running", "queued"):
            return 1, f"its known-good run is {st} ({rc.with_suffix('.log')})"
        if st == "ended" and code == "0":
            lift(p, alias, now)
            return 0, f"its known-good run of {off['probe']} passed: back in the spill pool"
        ended = rc.stat().st_mtime if rc.exists() else 0.0
        if code != str(remotecheck.FAULT_RC) and now - ended < KNOWN_GOOD_RETRY_S:
            return 1, (f"its known-good run of {off['probe']} failed ({code or st}); again after "
                       f"{KNOWN_GOOD_RETRY_S // 60} min")
    base, why = _known_good_start(p, cfg, alias, rc)
    if not base:
        return 1, f"no known-good run started: {why}"
    with p.db.tx():
        doc = _strikes(p.db)
        if isinstance(o := doc["hosts"].get(alias, {}).get("off"), dict):
            o["probe"] = base
            p.db.set_kv(STRIKES_KV, doc)
    return 1, f"a known-good run of {base} started there ({rc.with_suffix('.log')})"


def _known_good_start(p, cfg: dict | None, alias: str, rc: Path) -> tuple[str, str]:
    """Start the known-good run (known_good): (the base commit, "") or ("", why not)."""
    import json
    from . import detach, gatejudge, locks, project, push
    from .runner import boot_id
    repo, base = gatejudge._push_tip(p)
    if not base:
        return "", "the push branch tip is unreadable"
    configured, _ = push.repo_checks((cfg or {}).get("delivery") or {}, repo, p)
    cmds = [c for c in push.check_list(configured) if check_spills(c, cfg)]
    if not cmds:
        return "", "no configured check may spill"
    script = " && ".join(shlex.join(push.check_argv(c, commit=base)) for c in push.spill_to(cmds, alias, cfg))
    rc.parent.mkdir(parents=True, exist_ok=True)
    lock = locks.try_take([locks.job_lock(rc)], f"spill known-good run on {alias}", script)
    if lock is None:
        return "", "an earlier known-good run still runs"
    try:
        for f in (rc, rc.with_suffix(".log"), detach.lost(rc), detach.started(rc)):
            f.unlink(missing_ok=True)
        env = {k: v for k, v in project.command_env(p).items() if k not in ("TTP_LOCKS_HELD", "TTP_LOCKS_SHARED")}
        env["TTP_DETACH_RC_ONLY"] = "1"  # the checks' own exit codes are the verdict
        pid = detach.start(rc, rc.with_suffix(".log"), ["sh", "-c", script], str(repo), env, lock)
    finally:
        lock.close()
    project.durable_write(rc.parent / "detached.json", json.dumps([{"rc": str(rc), "pid": pid, "boot": boot_id(),
                                                                    "start": time.time()}]))
    return base, ""
