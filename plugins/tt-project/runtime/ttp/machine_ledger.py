# SPDX-FileCopyrightText: © 2026 Tenstorrent USA, Inc.
# SPDX-License-Identifier: Apache-2.0
"""Shared machines: one recovery owner per machine, and a change ledger every co-tenant sees.

Several projects of one user may use the same machine (each lists it in its charter's Resources: its
co-tenants). Two things keep them from working against each other:

Recovery owner. machines.json gives a machine a `recovery_owner` project and a `recovery_fallback`
(`ttp machines set <alias> --owner <project> [--fallback <project>]`). A co-tenant that sees the machine
down or held past its grace (a command watcher's observation with `machine` and `condition`, or `report`)
records the condition in the shared routes file; the first daemon to tick routes it, model-free, to the
owner: a high-severity note in its inbox (`upstream.send`), or an event when the owner is the daemon's own
project, which the coordinator takes as a tricky turn. When the owner cannot act (its daemon stopped or
stale, the project paused, its coordinator logged out or failing) for UNAVAILABLE_S, the condition goes to
the fallback, then to the user as an outage. Before each page, the ledger reads the owner's (then the
fallback's) own heal checks naming the machine, read-only (responsibilities.healthy_checks): while one that
observes the condition ran healthy and fresh (any such check for `down`, only a broker check for `held`)
and that project does not itself report the condition, the page is held, and that project gets one low
note per episode naming the reporting projects (for `down`, likely their own route problem).
A condition no co-tenant reported for CONDITION_GONE_S, or reported cleared, is over. With no owner set nothing is routed: each co-tenant's digest names the gap once.

Quiet outages (quiet_reason). Nobody is paged about a condition the harness already knows: a known outage
recorded with `ttp machines outage <alias> "<why>" [--owner <who>] [--covers <parts>] --expires <t>` (a
hardware repair, often owned by a human or an external ticket; `covers`, optional, lists the parts it explains
from OUTAGE_COVERS, or services on the machine by name, for co-tenant watchers and the harness's own heal checks,
which it then quiets only for results it explains (heal.outage_explains)), or an open change that expects the condition (`--expect down`).
Known outages are kept per machine and project: each project's entry is set again, expires and is cleared
on its own (`--clear` ends only the caller's, or `--by <project>`'s), and the machine counts as out while
any entry is open; status, the daily review and paging list every entry with its project, owner and end.
The owner's first page still goes, but nothing escalates to the fallback or the user, while: the user paused
a resource on the machine, a reporting heal check carries a `known_fault`, or no open task of any project on
this machine uses it (a task's resource on it that its project paused does not count). A reporter this
machine cannot read counts as needing it. Each such outage is recorded once per machine (`quiet`), for the
daily review (review_lines), never alerted; its user alert clears. Once the reason ends, the steps resume
from that moment.

Change ledger. Every live change to a shared machine (a drop-in, a disabled recovery switch, a pause) is
recorded with `ttp machines change add <alias> "<what>" --undo "<cmd>" (--expires <t> | --until-probe
"<cmd>" | --until-task <id>)`, or an until-probe with an --expires (it ends at whichever comes first): who made it (the project), why (the text), how to undo it and when it ends. Each co-tenant's
digest lists the open entries for machines in its Resources, one line each. An entry is overdue when it
expires, its until-probe passes (exit 0: what it waited for is over, so the undo is due; add and edit refuse
a probe that always exits 0, ends.always_succeeds, and Probes reports an older one instead of running it; add
and edit also run a new probe once, check_probe_unmet, and refuse one that passes already, unless --allow-met-probe) or its until-task
(a task of the project that made it, such as the follow-up that uses a staged build tree) is done, failed,
cancelled or gone; a probe-only or task-only entry also expires after PROBE_END_S, and a continuation task
re-extends it with `ttp machines change edit <id> --until-task <its own id>`. The daily review lists the
project's open entries whose task is over (task_lines). An overdue entry pages the project that made it (skipped
when that project is gone or paused, GONE_OR_PAUSED), then the machine's owner, then its fallback, each after the
one before cannot act for UNAVAILABLE_S or let REPAGE_S pass. A project's overdue entries reach its coordinator as
one item (batches, batch_text: each entry's what, undo and age with the renew, close or undo choices), which it
decides without the user's word. An entry is never paged to the user while a project is in its chain: the last
project in it is paged again once a day while the entry stays open (a new fingerprint per repeat), high once a
risky entry (change_risk) has been open USER_AFTER_S since its first page, and its coordinator asks the user
itself only if it cannot decide. Only an entry no project could ever take reaches the user. While its machine is in a known outage, held machine-wide or has a resource paused by the user
or for every project (change_quiet, quiet_reason's cross-project reasons), the project that made it still gets
its first page, but nothing escalates past it; the page records the reason (`quiet`), and once it ends the
steps resume from that moment. Unlike a condition's page, an overdue entry's page is normal: high only on a live serving machine
(tagged serving, live or server) past its end with no passing until-probe (alerts.change_severity). Each page
carries one fingerprint per entry and episode (alerts.change_fingerprint), so a project files its own event
and copies relayed by other projects' daemons once. Nothing is undone automatically unless asked (Auto-undo): whoever is paged runs the undo and closes the entry
(`ttp machines change close <id>`). An entry whose undo is a no-op (noop_undo: empty, `true`, `:`, or
`none` as a word, as in `none: <why>`) is never paged: once its until-probe passed PROBE_PASSES times in a row
(not one ends.always_succeeds refuses, nor a pass whose job failed), its until-task is done, failed or cancelled
(task_status; a deleted or unknown task, or one no daemon marks, pages as before) or, with no until-probe or
until-task, its time passed, the first daemon's route closes it under the lock, model-free and once (auto_close_rule), with
`auto_closed` and closed_by naming the rule. Probes run only in the daemon of the project that made the entry,
from its root, as end probes do, starting PROBE_GRACE_S after the entry; a probe counts as passed only after
PROBE_PASSES passes in a row (each logged with its output's tail), keeps running while the entry is open, and a
later "not yet" (1 or 75) clears the pass and its pages; a broken one (an exit code other than 0, 1, 75 or ssh's own 255, or a
timeout) queues one low `change_probe_broken` event per kind of breakage; the same daemon reads its until-tasks'
states. `ttp machines change edit <id> [--what] [--undo] [--expires] [--until-probe | --until-task]`
corrects an open entry in place (same id), with an edit trail in the entry; giving its until-probe again, even
the same one, drops its result and passes so far: it is judged afresh after PROBE_GRACE_S.

User-ordered changes. An entry with `--user-msg` keeps its undo refused by ruleguard's user_undo until the end
the user's own order named has passed. `--order-ends "<their words>"` with `--order-end-at <time>` or
`--order-end-probe <read-only cmd, exit 0 = ended>` (on add, or `edit <id>` for an entry already recorded, closed too)
records it as `order_end` (check_order_end: the words must stand verbatim in that message's own words, in agent
mode the owner's agent's too, else refused). `--order-end-msg <id>` cites a later user or owner message that ended
the order instead: the words are checked against it, it must be newer than the change, the entry records it, and
alone it ends the order at its time. Its owner's daemon stamps `order_ended_at` once it passed
(Probes._order_ends). Its --expires and until-probe stay review timers and never unlock the undo.

Auto-undo. `ttp machines change add ... --auto-undo` (or `edit <id> --auto-undo`; `--no-auto-undo` turns it
off) asks the recording project's daemon to run the undo itself, model-free, once the entry is due as the
auto-close judges it (_due: its until-probe passed PROBE_PASSES times in a row, or its --expires passed with no
until-probe, or with one for an EXPIRY_UNDO_KINDS entry such as a spill host's quarantine). It fits a quick, idempotent undo that is safe to run unattended (remove a scratch dir, clear a
hold). Add and edit refuse it (check_auto_undo) for a no-op undo (the auto-close covers it), an undo killscan
flags (a kill by name or pattern), an undo that runs the undo of a user-ordered change (ruleguard user_undo), an
until-probe that always exits 0, and an --until-task end. A due entry whose undo user_undo refuses by then (the order
came after it was recorded) is held, never run: it is recorded as given up and paged. Before each run
the daemon records a claim under the lock (try, time, its pid); the undo then runs from the project's root with
stdin from /dev/null, in a session and process group of its own, and is killed with its whole group after
AUTO_UNDO_TIMEOUT_S. Exit 0 closes the entry ("auto-undo ok", closed_by `auto-undo`); 1, 75 or 255 (not yet,
in use, host unreachable) retries after PROBE_GRACE_S, up to AUTO_UNDO_TRIES runs; any other exit, a timeout,
or a claim no running daemon holds (a restart interrupted the run: it is never run again) gives up
(`auto_undo_failed`, quoting the claim), and route then pages as for any overdue entry, with the output's tail.
Until then route pages nobody while that project can act and the entry stays due: an until-probe that says "not
yet" again ends the episode (a later pass starts afresh) and route pages it as any overdue entry. Every run, with its last AUTO_UNDO_TAIL_CHARS of
output, is kept in `auto_undo_runs` (`ttp machines change list --all`, `--json`). While the machine is under a
known outage, held machine-wide, or a resource on it is paused (the project's own pause or a shared one), the
undo waits, unrun and unpaged, and runs once that ends.

Test changes. `ttp machines change add ... --test` marks a change made for a test: `ttp ttr` labels the
recording project's incidents on that machine that start inside its window as tests (ttr.test_windows).
`--since <t>` backdates a new entry's start (`since`; its `added` stays when it was recorded): a delay back
(`2h`) or an ISO time, in the project's home zone unless it names one, not in the future and at most
SINCE_MAX_S back. `ttp machines change edit <id> --test` (`--no-test` undoes it) flags an entry, open or
closed, after the fact (set_test), so incidents already recorded inside its window are relabelled at the next
report; only the project that recorded it or the machine's recovery owner may, and the edit trail keeps when,
who and the old and new value. Unlike other edits, a flag edit is queued from a read-only sandbox.

Planned power cycles. `ttp machines change add <alias> "<why>" --power-cycle-at <t>` records a power-cycle
intent: an entry of kind `power_cycle` that needs no undo and closes itself POWER_CYCLE_AFTER_S after T
(never overdue; any co-tenant daemon closes it once past). It expects the machine `down` only from
POWER_CYCLE_LEAD_S before T until it ends (expects_now), so it never hides an outage outside the cycle. From POWER_CYCLE_LEAD_S before T until as long after it, each
daemon tells its running workers on that machine (the daemon's own host, or a task resource on it) once,
through their steer.md, to commit and hand off now (daemon.power_cycle_notices). An intent `ttp drain
--reboot` writes carries `hold_from`, when it was written: its window starts there when that is earlier
(cycle_window), so the drain is held and steered from its start (hostcycle); its expects still start
POWER_CYCLE_LEAD_S before T, which the drain moves to the cycle once it records it.

Both files live next to machines.json, written whole under one lock, so co-tenant daemons and CLIs never
lose each other's writes. Other projects' state is only read (their database, read-only), never written.

Queued requests. A worker whose sandbox keeps the user's tt-project home read-only (it may write only its
project's state, as a fenced Codex worker) cannot take the lock. Its `ttp machines change add` or `close`
then writes the checked request to REQUESTS under the project's state instead, named by a hash of its
content (request_id), and the project's own daemon records it on its next routing tick (apply_requests),
model-free. A retry of the same command finds the request already queued, or its open entry (which keeps
the request's id as `request`), and adds nothing; a daemon killed between the ledger write and the request's
removal finds that entry and only removes the request. A request the ledger refuses by then (its machine
gone) is kept as `<id>.failed.json` with the reason, and logged. `ttp machines change edit` is queued the
same way (op `edit`, or `test` for its --test or --no-test), checked against the ledger as read first, and
keeps the entry's id; so are `ttp machines outage` and its --clear (ops `outage`, `outage_clear`). An edit
records its request id in its `edits`, so a request applied twice edits once. Requests whose fields hold
times computed from a relative --expires are named by the command's own arguments instead (an edit's also by
the entry's edits so far, so a run after the daemon applied it edits anew). A queued clear withdraws the
project's queued outage on that machine, and never ends an outage begun after the clear was made.
`ttp machines add` and `set` queue their checked change to the machines list the same way (op `machine`, named
by the command's arguments, a relative --until made absolute); the daemon applies it again on the list as it
is then, unless the machine already reads as the queued entry (a request applied before its removal).

A page is never lost nor sent twice: `route` records each due page as pending, with a text fixed for its
step, and hands it to one daemon at a time (a claim that lapses after CLAIM_S); that daemon marks it
`delivered` only once it went out, or `release`s it for the next tick. A crash in between leaves it
pending, and the resend is idempotent (same inbox text, same event fingerprint, same alert episode).
"""
from __future__ import annotations

import contextlib
import errno
import hashlib
import json
import os
import re
import signal
import subprocess
import sys
import tempfile
import time
from datetime import datetime
from pathlib import Path
from typing import Any, Callable

from . import detach, ends, machines, netwait, outagetask, alerts, project
from .db import TERMINAL_TASK_STATES
from .util import flocked

LEDGER = "machine-changes.json"
ROUTES = "machine-routes.json"
LOCK = "machine-ledger.lock"
REQUESTS = "machine-requests"   # under a project's state: ledger writes a sandboxed worker queued (apply_requests)
UNWRITABLE = (errno.EROFS, errno.EACCES, errno.EPERM)   # the shared ledger is fenced off, not broken
CLAIM_S = 120               # a pending page one daemon took and did not mark delivered is retried after this
UNAVAILABLE_S = 1800         # a target that cannot act this long is passed over
REPAGE_S = 86400             # an item still open this long after its page is paged again, one step on
# Probes._renew: an own entry may be renewed this close to its expiry: a tenth of its span, within these
RENEW_LEAD_MIN_S, RENEW_LEAD_MAX_S = 600, 6 * 3600
RENEW_KEPT = 10              # renewals listed per entry (auto_renewed); one kept open by its end renews on
USER_AFTER_S = 86400         # a risky expired change still open this long after its first page is re-paged high

# Risk rule for an expired change record (change_risk): a risky one's daily re-page to its last project is high once
# its projects left it USER_AFTER_S (it never goes to the user's chat). Risky: its text or undo names a stopped or disabled service or recovery switch, a
# pause, a reservation or drain, firewall, network, ssh or credential matters, mounts, kernel or driver settings
# (_RISKY_RE; a dotted unit name such as x.service counts), or its undo starts, enables, restarts or reloads a
# service (_UNDO_RISKY_RE); a change on a live serving machine
# (alerts.serving_machine); and an unclassified change (neither list matches) on a machine whose recovery owner
# or fallback is another project. Harmless, re-paged at its usual severity: a no-op undo, and test or scratch dirs, helper
# scripts, soak runs and restarts, logs, caches, worktrees and ledger edits (_HARMLESS_RE) on a machine that
# serves nothing. A risky word wins over a harmless one.
_RISKY_RE = re.compile(
    r"\b(?:systemctl\s+(?:stop|disable|mask)|(?:stop(?:ped)?|disabl(?:e|ed)|mask(?:ed)?)\b(?:[^.;]|\.(?=\S)){0,40}?"
    r"\b(?:service|unit|daemon|timer|socket|watchdog|recovery)|recovery|paused?|pauses|firewall|iptables|nftables|ufw|"
    r"network|netplan|routes?|dns|resolv\.conf|vpn|sshd?|authorized_keys|credentials?|tokens?|secrets?|"
    r"passwords?|passwd|sudoers?|certs?|certificates?|keys?|fstab|mounts?|sysctl|modprobe|kernel|drivers?|"
    r"firmware|reservations?|reserved|cordon(?:ed)?|drain(?:ed)?)\b", re.I)
_UNDO_RISKY_RE = re.compile(r"\bsystemctl\s+(?:start|enable|unmask|(?:try-|reload-or-)?restart|reload)\b|"
                            r"\bservice\s+\S+\s+(?:start|restart|reload)\b", re.I)
_HARMLESS_RE = re.compile(r"\b(?:tests?|testing|tmp|temp|scratch|helpers?|scripts?|soak\w*|restart\w*|ledger|logs?|"
                          r"cache|worktrees?|bundles?|mkdir|rm\s+-r\w*)\b|/tmp/|/dev/shm/", re.I)
GRACE_S = 1800               # default: how long a condition lasts before it is routed
CONDITION_GONE_S = 3 * 3600  # a condition nobody reported this long is over
PROBE_END_S = 7 * 86400      # an entry with only an until-probe or until-task is overdue after this anyway
PROBE_GRACE_S = 300          # an until-probe first runs this long after its entry (or its new probe) was made
PROBE_PASSES = 2             # passes in a row before an until-probe counts as passed
ADD_PROBE_TIMEOUT_S = 10     # how long `change add` and `edit` wait for its until-probe's first run (check_probe_unmet)
CLOSED_KEPT_S = 30 * 86400   # closed entries kept this long
SINCE_MAX_S = 7 * 86400      # `change add --since` backdates a start at most this far
TEXT_CHARS = 300
CONDITIONS = ("down", "held")
WRAP_MISSING = "checks_wrap_missing_"   # per-wrapper informational conditions; never routed or paged
# what a known outage explains (`ttp machines outage --covers`), besides a service's name; none given:
# the whole machine
OUTAGE_COVERS = ("host", "power", "network", "tray", "chip", "fabric")
COVER_NAME = re.compile(r"[a-z0-9][a-z0-9._-]{0,63}")   # a service a known outage names
OUTAGE_ENTRIES = "outage_entries"   # routes-file key: {alias: {project: known outage entry}}
QUIET_KEPT_S = 2 * 86400     # a quiet outage's daily-review record is kept this long after it was last seen
OUTAGE_STEP_S = 7200       # extension step for an end-when probe that still fails near the end
OUTAGE_MAX_S = 7 * 86400   # ... to at most this long in all
OUTAGE_RENEWED = "outage_renewed"   # routes-file key: {alias: {"by", "count", "at", "until"}} for the daily review
REVIEW_S = 86400             # the daily review lists the quiet outages seen within this
GAP_KV = "machine_owner_gap_named"
POWER_CYCLE = "power_cycle"
POWER_CYCLE_LEAD_S = 600     # running workers on the machine are told to hand off this long before the cycle
POWER_CYCLE_AFTER_S = 3600   # a power-cycle intent closes itself this long after its time
USER = "the user"
# The coordinator digest shows each change on one line of about DIGEST_LINE_CHARS (change_line's clip): a
# long reason, undo or probe would otherwise fill the digest, which every turn writes to the cache again.
DIGEST_LINE_CHARS = 300
CLIP_PART_CHARS = 80   # an undo, until-probe or overdue cause in a clipped line
CLIP_WHAT_MIN = 60     # the reason keeps at least this much


def _path(name: str) -> Path:
    return project.HOME_DIR / name


def _locked():
    """The one lock both files are read and written under."""
    return flocked(_path(LOCK))


def _read(name: str, empty: dict) -> dict:
    try:
        doc = json.loads(_path(name).read_text())
    except (OSError, ValueError):
        return json.loads(json.dumps(empty))
    return doc if isinstance(doc, dict) else json.loads(json.dumps(empty))


def _write(name: str, doc: dict) -> None:
    project.write_json(_path(name), doc, 0o600)


def _squashed(text: Any, chars: int = TEXT_CHARS) -> str:
    return " ".join(str(text or "").split())[:chars]


# ledger -------------------------------------------------------------------------------------------

def add_change(alias: str, what: str, undo: str, by: str, expires: Any = None, until_probe: str | None = None,
               task: int | None = None, now: float | None = None, expects=None, extra: dict | None = None,
               until_task: int | None = None, queue: Path | None = None, test: bool = False,
               since: float | None = None, where=None, auto_undo: bool = False, project=None,
               allow_met_probe: bool = False, warn: Callable[[str], None] | None = None,
               order_end: dict | None = None, undo_on: str | None = None) -> dict:
    """Record a live change to machine `alias` made by project `by`; returns the entry. `queue`: the project's
    state dir, where the change is queued for its daemon when the shared ledger is read-only here (returns
    the request then, with `queued`: its id; see Queued requests). `expects`: the
    event fingerprints or machine conditions (down, held) the change is known to cause, which then
    keep the coordinator's turn routine (coordinator._known_case). `extra`: more fields (a kind).
    `until_task`: a task of project `by` whose end (done, failed, cancelled, gone) makes it overdue
    (check_task validates it). `test`: the change is made for a test, so `ttp ttr` labels this project's
    incidents on `alias` that start while it is open as tests (ttr.test_windows). `since`: an epoch time the
    change started before it was recorded (parse_since): its window starts there. `where`: the zone a
    zone-less --expires is read in (ends.parse_expires). `auto_undo`: the recording project's daemon runs the
    undo itself once the entry is due (module doc: Auto-undo; check_auto_undo refuses unsafe ones). `project`
    (a Project): run the until-probe once first, as its daemon would (check_probe_unmet; `allow_met_probe`,
    `warn`). `order_end` ({words, at or probe}): the end a user-ordered entry's order named (check_order_end).
    `undo_on`: the machine its undo runs on (undo_on_alias; recorded with who set it, `undo_on_by`), which
    alone user_undo guards then."""
    now = time.time() if now is None else now
    if since is not None and not now - SINCE_MAX_S <= float(since) <= now:
        raise ValueError(f"--since must lie within the last {SINCE_MAX_S / 86400:g} days, not in the future")
    if alias not in machines.load():
        raise ValueError(f"no machine {alias!r} in `ttp machines list`")
    what, undo, probe = _squashed(what), _squashed(undo, 1000), _squashed(until_probe, ends.PROBE_CHARS)
    if not what or not undo:
        raise ValueError("say what changed and give the --undo command")
    if probe and until_task:
        raise ValueError("give one end: --until-probe or --until-task")
    if not expires and not probe and not until_task:
        raise ValueError(END_HINT)
    if probe:
        ends.check_sh(probe, "--until-probe")
        ends.check_not_trivial(probe, "--until-probe")
    if auto_undo:
        check_auto_undo(undo, probe, until_task)
    if probe and project is not None:
        check_probe_unmet(project, probe, allow_met_probe, warn)
    end = float(expires) if isinstance(expires, (int, float)) else \
        ends.parse_expires(expires, now, where=where) if expires else now + PROBE_END_S   # a number: an epoch time
    fields = {"alias": alias, "what": what, "undo": undo, "by": by, "task": task, "added": now, "expires": end,
              "probe": probe or None, **({"until_task": int(until_task)} if until_task else {}),
              **({"test": True} if test else {}), **({"since": float(since)} if since is not None else {}),
              **({"auto_undo": True} if auto_undo else {}), **(extra or {}),
              **({"undo_on": undo_on_alias(undo_on), "undo_on_by": _undo_on_by(by)} if undo_on else {})}
    if order_end:
        fields["order_end"] = check_order_end(project, fields.get("user_msg"), now=now, where=where,
                                              made=fields.get("since", now), **order_end)
    from . import ruleguard
    # check_auto_undo cannot see an entry not yet recorded
    if auto_undo and ruleguard.enforced("user_undo", {}) and ruleguard.undo_guarded(fields):
        raise ValueError("--auto-undo refuses a user-ordered change (--user-msg) whose order end has not passed: its "
                         "undo stays refused (ruleguard user_undo) until then; turn it on with `edit` once it has")
    if expects:
        fields["expects"] = [_squashed(x, 200) for x in expects if _squashed(x, 200)]
    try:
        return _store_change(fields)
    except OSError as e:
        if queue is None or e.errno not in UNWRITABLE:
            raise
        return _queue(queue, "add", fields)


ORDER_WORDS_MIN = 8   # --order-ends words shorter than this name no end


def undo_on_alias(name: str) -> str:
    """The `ttp machines list` alias `--undo-on` names (machines.aliases_named); refuses none or several, and
    a task's run: it frees a user-ordered undo elsewhere, so only the coordinator or the user sets it."""
    if os.environ.get("TTP_TASK"):
        raise ValueError("--undo-on is the coordinator's or the user's: a task's run cannot free a user-ordered undo")
    named = machines.aliases_named(name, machines.load())
    if len(named) != 1:
        raise ValueError(f"--undo-on {name!r} names {'no machine' if not named else 'several machines'} in "
                         f"`ttp machines list`: give its alias")
    return named.pop()


def _undo_on_by(by: str) -> str:
    """Who sets an `undo_on`: project `by` and the run's role, coordinator or user."""
    from . import coordtools
    return f"{by} ({'coordinator' if os.environ.get(coordtools.ROLE_ENV) == 'coordinator' else 'user'})"


def check_order_end(p, user_msg, words: str = "", at: Any = None, probe: str | None = None,
                    now: float | None = None, where=None, msg: Any = None, made: float | None = None) -> dict:
    """The `order_end` of a user-ordered entry (message `user_msg`, read from project `p`'s chat log), fail
    closed: `words` must stand in that message's own words, in agent mode the owner's agent's too
    (coordinator._verbatim_said, as ruleguard._norm compares), with exactly one of `at` (a time; one already
    past is taken, the tend stamps it at once) or `probe` (read-only, exit 0 = ended). `msg`: a later user (or
    owner) message that ended the order instead; the words are checked against it, it must be newer than the
    change (`made`), it is recorded as `msg`, and with neither `at` nor `probe` its own time is the end."""
    from . import coordinator, relay, ruleguard
    if not user_msg:
        raise ValueError("--order-ends goes only on a user-ordered change (--user-msg): it names the end of that order")
    later = msg is not None and str(msg) != str(user_msg)
    cite = msg if later else user_msg
    words = _squashed(words, 500)
    if len(words) < ORDER_WORDS_MIN or (at and probe) or not (at or probe or later):
        raise ValueError('give --order-ends "<the user\'s words naming the end>" with one of --order-end-at <time> '
                         'or --order-end-probe "<read-only cmd, exit 0 = ended>", or --order-end-msg <a later '
                         'message id> alone')
    try:
        said = coordinator._verbatim_said(p.db, f"user msg #{int(cite)}", relay.agent_orders(p.config())) \
            if p is not None else ""
        sent = float(p.db.q("SELECT ts FROM messages WHERE id=?", (int(cite),))[0]["ts"]) if said and later else 0.0
    except Exception:   # no chat log here: unchecked words never unlock an undo
        said = ""
    if not said:
        raise ValueError(f"--order-ends refused: user message #{cite} cannot be read here, so the words cannot "
                         f"be checked; record it from the project that logged it")
    if later and not (made and sent > float(made)):
        raise ValueError(f"--order-end-msg refused: message #{cite} is not newer than the change; cite a message "
                         f"sent after it, or give the change's own message's words")
    if ruleguard._norm(words) not in ruleguard._norm(said):
        raise ValueError(f"--order-ends refused: {words!r} is not in the user's own words of message #{cite}; "
                         f"quote the end they named exactly")
    by = {"msg": int(cite)} if later else {}
    if probe:
        probe = _squashed(probe, ends.PROBE_CHARS)
        ends.check_sh(probe, "--order-end-probe")
        ends.check_not_trivial(probe, "--order-end-probe")
        return {"words": words, "probe": probe, **by}
    now = time.time() if now is None else now
    try:
        when = float(at) if isinstance(at, (int, float)) else ends.parse_expires(at, now, "--order-end-at", where=where) \
            if at else min(sent, now)
    except ValueError as e:
        if "already past" not in str(e):
            raise
        when = now   # an end that passed already: the daemon stamps it on its next tick
    return {"words": words, "at": when, **by}


def check_probe_unmet(p, probe: str, allow_met: bool = False, warn: Callable[[str], None] | None = None) -> None:
    """`change add` and `edit`: run until-probe `probe` once in project `p`'s context, as Probes does (ends.probe_once),
    for at most ADD_PROBE_TIMEOUT_S. Exit 0 means the change is over already, so the entry would be overdue at
    once: raises ValueError, unless `allow_met` (then a warning). A timeout, a probe that cannot run or one
    that exits with a code other than "not yet" (ends.NOT_YET_RCS) is recorded anyway, with a warning naming
    it; a 255 too, since only the daemon tells an unreachable host from a broken probe."""
    warn = warn or (lambda msg: print(msg, file=sys.stderr))
    rc, out = ends.probe_once(p, probe, ADD_PROBE_TIMEOUT_S)
    tail = f": {_squashed(out, 200)}" if out.strip() else ""
    if rc == 0:
        if not allow_met:
            raise ValueError(f"the --until-probe already passes (exit 0 now), so the entry would be overdue at "
                             f"once: give a probe that stays false until the change should end, or use --expires "
                             f"(--allow-met-probe records it anyway)")
        warn(f"warning: the --until-probe already passes (exit 0 now): the entry is overdue at once "
             f"(recorded, --allow-met-probe){tail}")
    elif rc == "timeout":
        warn(f"warning: the --until-probe did not finish within {ADD_PROBE_TIMEOUT_S}s (killed): recorded; the "
             f"daemon gives it {ends.PROBE_TIMEOUT_S}s, counts a timeout as not yet and reports it broken if it "
             f"keeps timing out there")
    elif isinstance(rc, str):
        warn(f"warning: the --until-probe {rc}: recorded; the daemon reports it broken until it runs")
    elif rc == 255:
        warn(f"warning: the --until-probe exits 255 now (ssh could not reach a host, or the probe is broken): "
             f"recorded; the daemon tells which{tail}")
    elif rc not in ends.NOT_YET_RCS and detach.failed_check(probe, rc):
        warn(f"warning: the detached job the --until-probe waits on ended but failed (exit {rc} now): recorded, "
             f"but the entry is overdue at once{tail}")
    elif rc not in ends.NOT_YET_RCS:
        warn(f"warning: the --until-probe exits {rc} now, which the daemon treats as a broken probe (only 0 = "
             f"over, 1 or 75 = not yet): recorded{tail}")


def parse_since(raw: str, now: float | None = None, where=None) -> float:
    """`change add --since`: a delay back (`2h`, `3d`) or an ISO date or time, in the zone of `where` (a
    Project, settings or zone name; None: timefmt.ambient()) unless it names one. Refuses a time ahead of now or more than
    SINCE_MAX_S back."""
    now = time.time() if now is None else now
    s = str(raw or "").strip()
    m = re.fullmatch(r"([0-9]+) ?([smhdw])", s)
    if m:
        at = now - int(m[1]) * {"s": 1, "m": 60, "h": 3600, "d": 86400, "w": 7 * 86400}[m[2]]
    else:
        iso = re.sub(r"([+-][0-9]{2})([0-9]{2})$", r"\1:\2", s.replace(" ", "T", 1).replace("Z", "+00:00"))
        try:
            d = datetime.fromisoformat(iso)
        except ValueError:
            raise ValueError(f"--since {raw!r}: use a delay back such as 2h, or an ISO time such as "
                             f"2026-10-05T09:00") from None
        from . import timefmt
        at = (d if d.tzinfo else d.replace(tzinfo=timefmt.reading_zone(where))).timestamp()
    if at > now:
        raise ValueError(f"--since {raw!r} is in the future: a change's start can only be backdated")
    if at < now - SINCE_MAX_S:
        raise ValueError(f"--since {raw!r} is more than {SINCE_MAX_S / 86400:g} days back")
    return at


def _store_change(fields: dict, request: str | None = None) -> dict:
    """Append entry `fields` under the next id; with `request`, only once: an open entry already made from
    that request is returned instead."""
    with _locked():
        doc = _read(LEDGER, {"next": 1, "changes": []})
        if request:
            done = next((c for c in doc.get("changes", []) if isinstance(c, dict) and c.get("request") == request
                         and not c.get("closed")), None)
            if done:
                return done
        n = int(doc.get("next") or 1)
        entry = {"id": n, **fields, **({"request": request} if request else {})}
        doc["next"] = n + 1
        doc["changes"] = [c for c in doc.get("changes", []) if not c.get("closed")
                          or float(fields["added"]) - float(c["closed"]) < CLOSED_KEPT_S] + [entry]
        _write(LEDGER, doc)
    return entry


def add_power_cycle(alias: str, at: Any, by: str, why: str = "", task: int | None = None,
                    now: float | None = None, extra: dict | None = None, queue: Path | None = None,
                    where=None) -> dict:
    """Record a planned power cycle of `alias` at `at` (a delay or a time, as --expires takes, read in `where`'s zone).
    `extra`: more fields (`ttp drain --reboot` adds the boot it was made on and its reason)."""
    now = time.time() if now is None else now
    when = ends.parse_expires(at, now, what="--power-cycle-at", where=where)
    what = f"power-cycle intent, at {ends.shown(when, where)}" + (f": {_squashed(why)}" if _squashed(why) else "")
    return add_change(alias, what, "none: a planned power cycle; the entry closes itself after it", by,
                      expires=when + POWER_CYCLE_AFTER_S, task=task, now=now, expects=["down"],
                      extra={**(extra or {}), "kind": POWER_CYCLE, "at": when}, queue=queue, where=where)


def cycle_window(c: dict) -> tuple[float, float]:
    """(start, end) of power-cycle intent c's window: POWER_CYCLE_LEAD_S either side of its time, starting
    at its `hold_from` instead when that is earlier (a drain's intent holds from when it was written)."""
    at = float(c.get("at") or 0)
    start = at - POWER_CYCLE_LEAD_S
    if isinstance(c.get("hold_from"), (int, float)):
        start = min(start, float(c["hold_from"]))
    return start, at + POWER_CYCLE_LEAD_S


def power_cycles_due(now: float | None = None) -> list[dict]:
    """Open power-cycle intents whose window (cycle_window) holds now."""
    now = time.time() if now is None else now
    return [c for c in changes() if c.get("kind") == POWER_CYCLE
            and cycle_window(c)[0] <= now <= cycle_window(c)[1]]


def retime_power_cycle(cid: int, at: float, by: str, now: float | None = None,
                       hold_from: float | None = None, drain: float | None = None) -> dict:
    """Move open power-cycle intent #cid to epoch time `at` (its end follows), with an edit trail: a drain
    that runs longer pushes it on, and the cycle itself, once recorded, brings it to now. `hold_from`: its
    window also starts no later than that (and no later than it did), in the same write, so a drain that
    takes up an intent and pushes it on keeps holding from now. `drain`: the start time of the drain that
    moves it, kept in the edit so its edits are told from another drain's of the same project."""
    now = time.time() if now is None else now
    with _locked():
        doc = _read(LEDGER, {"next": 1, "changes": []})
        c = next((c for c in doc.get("changes", []) if isinstance(c, dict) and c.get("id") == cid
                  and c.get("kind") == POWER_CYCLE and not c.get("closed")), None)
        if c is None:
            raise ValueError(f"no open power-cycle intent #{cid}")
        what = str(c.get("what") or "")
        new = {"at": at, "expires": at + POWER_CYCLE_AFTER_S,
               "what": f"power-cycle intent, at {ends.shown(at)}" + (f": {what.split(': ', 1)[1]}" if ": " in what else "")}
        if hold_from is not None:
            new["hold_from"] = min(cycle_window(c)[0], float(hold_from))
        c.setdefault("edits", []).append({"at": now, "by": by, "was": {k: c.get(k) for k in new}}
                                         | ({"drain": drain} if drain is not None else {}))
        c.update(new)
        _write(LEDGER, doc)
        return c


# The fields a retime moves (retime_power_cycle) and a restore puts back (restore_power_cycle).
RETIMED = ("at", "expires", "what", "hold_from")


def restore_power_cycle(cid: int, was: dict, by: str, mark: str, now: float | None = None,
                        edits: int | None = None) -> dict:
    """Put open power-cycle intent #cid's time fields (RETIMED) back to `was` (a None or missing field is
    removed), with an edit trail entry that carries `mark` as `undo`; once per mark: a second call with the
    same mark changes nothing. `edits`: the length of the edit trail `was` was worked out from; when the
    trail has grown since, nothing changes either (the caller works it out again)."""
    now = time.time() if now is None else now
    with _locked():
        doc = _read(LEDGER, {"next": 1, "changes": []})
        c = next((c for c in doc.get("changes", []) if isinstance(c, dict) and c.get("id") == cid
                  and c.get("kind") == POWER_CYCLE and not c.get("closed")), None)
        if c is None:
            raise ValueError(f"no open power-cycle intent #{cid}")
        if any(e.get("undo") == mark for e in c.get("edits") or []) \
                or edits is not None and len(c.get("edits") or []) != edits:
            return c
        c.setdefault("edits", []).append({"at": now, "by": by, "was": {k: c.get(k) for k in RETIMED}, "undo": mark})
        for k in RETIMED:
            if was.get(k) is None:
                c.pop(k, None)
            else:
                c[k] = was[k]
        _write(LEDGER, doc)
        return c


# queued requests (see Queued requests) ------------------------------------------------------------

# fields a retry of the same command may change (it runs later): left out of its request id
UNHASHED = ("added", "at", "expires", "since")


def request_id(op: str, fields: dict, given: dict | None = None) -> str:
    """The id of request `op` with `fields`: the same command run again gets the same one. `given`: the
    command's own arguments, hashed instead of `fields` when these hold times computed from them (an edit's
    or an outage's end from a relative --expires), which a run a moment later computes anew."""
    key = given if given is not None else {k: v for k, v in fields.items() if k not in UNHASHED}
    return hashlib.sha256(json.dumps([op, key], sort_keys=True, default=str).encode()).hexdigest()[:16]


class QueueError(ValueError):
    """A request that could not be queued: a write failure, not a refused request."""


def _queue(state: Path, op: str, fields: dict, given: dict | None = None, fresh: bool = False) -> dict:
    """Queue `op` for the project daemon in `state` (once per request id: request_id with `given`); returns
    the request. `fresh`: a request queued already is written again with these fields (a clear's time)."""
    rid = request_id(op, fields, given)
    req = {"queued": rid, "op": op, "fields": fields}
    if op == "add":
        made = next((c for c in changes() if c.get("request") == rid), None)
        if made:
            return made   # recorded already: a retry adds nothing
    path = Path(state) / REQUESTS / f"{rid}.json"
    try:
        if not fresh:
            return {**json.loads(path.read_text()), "queued": rid}   # queued already
    except (OSError, ValueError):
        pass
    try:
        project.write_json(path, req, 0o600)
    except OSError as e:
        raise QueueError(f"the shared machine ledger is read-only here ({_path(LEDGER).parent}) and the request "
                         f"could not be queued in {path.parent} ({e.strerror}): run the command where the "
                         f"ledger is writable, or ask the coordinator to") from None
    return req


def pending(state: Path) -> list[dict]:
    """The requests queued in project state dir `state`, oldest first."""
    def age(f: Path) -> float:
        try:
            return f.stat().st_mtime
        except OSError:
            return 0.0
    out = []
    for f in sorted(Path(state, REQUESTS).glob("*.json"), key=age):
        if f.name.endswith(".failed.json"):
            continue
        try:
            req = json.loads(f.read_text())
        except (OSError, ValueError):
            continue
        if isinstance(req, dict) and isinstance(req.get("fields"), dict):
            out.append({**req, "queued": f.stem})
    return out


def apply_requests(state: Path, log: Callable[[str], None] = print) -> list[dict]:
    """Record the requests queued in project state dir `state` (oldest first) in the ledger, each once, and
    remove it; one the ledger refuses is kept as `<id>.failed.json` with the reason. Returns the entries."""
    done = []
    for req in pending(state):
        rid, f, path = req["queued"], req["fields"], Path(state, REQUESTS, req["queued"] + ".json")
        try:
            if req.get("op") == "add":
                if f.get("alias") not in machines.load():
                    raise ValueError(f"no machine {f.get('alias')!r} in `ttp machines list`")
                c = _store_change(f, request=rid)
                log(f"machine change #{c['id']} on {c['alias']} recorded from queued request {rid}")
            elif req.get("op") == "test":
                c = _set_test(int(f["id"]), f.get("by") or "", bool(f.get("test")), float(f.get("at") or time.time()))
                log(f"machine change #{c['id']} test flag set to {bool(f.get('test'))} from queued request {rid}")
            elif req.get("op") == "close":
                try:
                    c = _close_entry(int(f["id"]), f.get("why") or "", f.get("by") or "", float(f.get("at") or time.time()))
                    log(f"machine change #{c['id']} closed from queued request {rid}")
                except ValueError:
                    c = {"id": f.get("id")}   # closed already: by an earlier run of this request, or by someone else
            elif req.get("op") == "edit":
                try:
                    c = _edit(f, request=rid)
                    log(f"machine change #{c['id']} edited from queued request {rid}")
                except ValueError as e:
                    if "already says that" not in str(e):
                        raise
                    c = {"id": f.get("id")}   # edited so already: by an earlier run of this request, or by someone else
            elif req.get("op") == "outage":
                if f.get("alias") not in machines.load():
                    raise ValueError(f"no machine {f.get('alias')!r} in `ttp machines list`")
                _set_outage(f["alias"], f["by"], dict(f["rec"]))
                c = {"alias": f["alias"], "outage": f["rec"]}
                log(f"known outage on {f['alias']} recorded from queued request {rid}")
            elif req.get("op") == "outage_clear":
                at = float(f.get("at") or time.time())
                _, newer = _clear_outage(f["alias"], f.get("by"), at, before=at)   # cleared already: no-op
                c = {"alias": f["alias"], "outage": outages().get(f["alias"])}
                log(f"known outage on {f['alias']} cleared from queued request {rid}" if not newer else
                    f"queued request {rid} to clear the known outage on {f['alias']} left {', '.join(newer)}'s "
                    f"in place: it began after the request was made")
            elif req.get("op") == "machine":
                c = dict(f["entry"])
                if machines.applied(f["alias"], c):   # saved already: by an earlier run of this request
                    pass
                else:
                    c = machines.update(f["alias"], f.get("args"), f.get("owner"), f.get("fallback"))
                    log(f"machine {f['alias']} saved in the machines list from queued request {rid}")
            else:
                raise ValueError(f"unknown request {req.get('op')!r}")
        except (ValueError, TypeError, KeyError) as e:
            log(f"queued machine-ledger request {rid} refused: {e}")
            project.write_json(path.with_name(f"{rid}.failed.json"), {**req, "error": str(e)}, 0o600)
        else:
            done.append(c)
        path.unlink(missing_ok=True)
    return done


END_HINT = "give an end: --expires <delay or time>, --until-probe <command> or --until-task <id>"


def check_task(p, tid: int) -> None:
    """Refuse an until-task that is not an open task of project `p` (the entry's author)."""
    row = p.db.task(int(tid))
    if row is None:
        raise ValueError(f"no task #{tid} in project {p.name}: --until-task names one of its open tasks")
    if row["status"] in TERMINAL_TASK_STATES:
        raise ValueError(f"task #{tid} is {row['status']} already: give an open task, or another end")


def task_over(p, tid: Any) -> str:
    """Why until-task `tid` of project `p` is over ("" while it is open): done, failed, cancelled or gone."""
    try:
        row = p.db.task(int(tid))
    except (TypeError, ValueError):
        return f"its until-task #{tid} is not a task id"
    if row is None:
        return f"its until-task #{tid} is gone"
    return f"its until-task #{tid} is {row['status']}" if row["status"] in TERMINAL_TASK_STATES else ""


def changes(aliases=None, open_only: bool = True) -> list[dict]:
    doc = _read(LEDGER, {"changes": []})
    return [c for c in doc.get("changes", []) if isinstance(c, dict) and (not open_only or not c.get("closed"))
            and (aliases is None or c.get("alias") in aliases)]


def close_change(cid: int, why: str = "", by: str = "", now: float | None = None,
                 queue: Path | None = None) -> dict:
    """Close open entry #cid. `queue`: as add_change's (the request is returned, with `queued`)."""
    now = time.time() if now is None else now
    try:
        return _close_entry(cid, why, by, now)
    except OSError as e:
        if queue is None or e.errno not in UNWRITABLE:
            raise
        if not any(c.get("id") == cid for c in changes()):
            raise ValueError(f"no open machine change #{cid}") from None
        return _queue(queue, "close", {"id": cid, "why": why, "by": by, "at": now})


def _close_entry(cid: int, why: str, by: str, now: float) -> dict:
    with _locked():
        doc = _read(LEDGER, {"next": 1, "changes": []})
        for c in doc.get("changes", []):
            if c.get("id") == cid and not c.get("closed"):
                c.update(closed=now, closed_why=_squashed(why) or "closed", closed_by=by)
                _write(LEDGER, doc)
                return c
    raise ValueError(f"no open machine change #{cid}")


def mark_announced(cid: int, now: float | None = None) -> None:
    """Note that power-cycle intent #cid was announced in its project's chat (the host_reboot rule reads it)."""
    now = time.time() if now is None else now
    with _locked():
        doc = _read(LEDGER, {"next": 1, "changes": []})
        for c in doc.get("changes", []):
            if c.get("id") == cid and not c.get("announced"):
                c["announced"] = now
                _write(LEDGER, doc)
                return


def set_test(cid: int, by: str, test: bool, now: float | None = None, queue: Path | None = None) -> dict:
    """Flag entry #cid, open or closed, as made for a test (`test`) or not, after the fact: `ttp ttr` then labels
    the incidents inside its window afresh. Only its author or its machine's recovery owner (`by`) may. Keeps
    the entry; appends {at, by, was: {test}, test} to its `edits`. `queue`: as add_change's."""
    now = time.time() if now is None else now
    c = next((c for c in changes(open_only=False) if c.get("id") == cid), None)
    if c is None:
        raise ValueError(f"no machine change #{cid}")
    _test_owner_ok(c, by)
    if bool(c.get("test")) == bool(test):
        raise ValueError(f"machine change #{cid} is {'already' if test else 'not'} flagged as a test: nothing to change")
    try:
        return _set_test(cid, by, bool(test), now)
    except OSError as e:
        if queue is None or e.errno not in UNWRITABLE:
            raise
        return _queue(queue, "test", {"id": cid, "test": bool(test), "by": by, "at": now})


def _test_owner_ok(c: dict, by: str) -> None:
    owner = (machines.load().get(c.get("alias")) or {}).get("recovery_owner")
    if not by or by not in (c.get("by"), owner):
        raise ValueError(f"machine change #{c.get('id')} was recorded by {c.get('by') or '?'}: only that project"
                         + (f" or {c.get('alias')}'s recovery owner ({owner})" if owner else "")
                         + f" may flip its test flag, not {by or 'an unnamed caller'}; run it inside that project")


def _set_test(cid: int, by: str, test: bool, now: float) -> dict:
    with _locked():
        doc = _read(LEDGER, {"next": 1, "changes": []})
        c = next((c for c in doc.get("changes", []) if isinstance(c, dict) and c.get("id") == cid), None)
        if c is None:
            raise ValueError(f"no machine change #{cid}")
        _test_owner_ok(c, by)
        was = bool(c.get("test"))
        if was == test:
            return c   # flipped already (a queued request run again, or by someone else)
        if test:
            c["test"] = True
        else:
            c.pop("test", None)
        c.setdefault("edits", []).append({"at": now, "by": by, "was": {"test": was}, "test": test})
        _write(LEDGER, doc)
        return c


def edit_change(cid: int, by: str, what: str | None = None, undo: str | None = None, expires: Any = None,
                until_probe: str | None = None, now: float | None = None, until_task: int | None = None,
                where=None, auto_undo: bool | None = None, project=None, allow_met_probe: bool = False,
                warn: Callable[[str], None] | None = None, queue: Path | None = None,
                expires_only: bool = False, order_end: dict | None = None, undo_on: str | None = None) -> dict:
    """Correct open entry #cid in place: its text, undo command or end (--expires, --until-probe or
    --until-task, as add_change takes them, an --until-probe with an --expires too; an --expires alone moves
    only the time and keeps the entry's until-probe or until-task, `expires_only` drops them; the same until-task again
    restarts its PROBE_END_S, so a continuation task re-extends the entry, and the same until-probe again keeps
    its end but is judged afresh). Keeps its id, alias, author and creation time; records who edited it, when
    and the values it replaced in `edits`. A new end starts afresh (`page_from`): its until-probe result and overdue
    pages are dropped. Refuses an unknown id, a closed one (but for an `order_end` alone), a power-cycle intent's undo or end, and an edit
    that changes nothing. `where`: the zone a zone-less --expires is read in (ends.parse_expires). `auto_undo`:
    turn the auto-undo on (True, checked by check_auto_undo against the entry's undo and probe as edited) or
    off (False); refused while one runs. A new undo, end or auto-undo setting starts its tries afresh. `project`
    (a Project): run a given until-probe once first, outside the ledger lock, as add_change does
    (check_probe_unmet; `allow_met_probe`, `warn`); refused, the entry is left unchanged. `queue`: as
    add_change's: the checked edit is queued (op `edit`) and the request returned, with `queued`. `order_end`:
    record or replace a user-ordered entry's order end (check_order_end, against its `user_msg`, newer than its
    start). `undo_on`: as add_change's, also on a closed entry."""
    now = time.time() if now is None else now
    if sum(map(bool, (expires, until_probe, until_task))) > 1 and not (expires and until_probe and not until_task):
        raise ValueError("give one end: --expires, --until-probe (with or without --expires) or --until-task")
    if expires_only and (not expires or until_probe or until_task):
        raise ValueError("--expires-only goes with --expires alone")
    new: dict[str, Any] = {}
    if what is not None:
        new["what"] = _squashed(what)
    if undo is not None:
        new["undo"] = _squashed(undo, 1000)
    if not all(new.values()):
        raise ValueError("the text and the --undo command cannot be empty")
    if until_probe is not None:
        probe = _squashed(until_probe, ends.PROBE_CHARS)
        if not probe:
            raise ValueError("the --until-probe command cannot be empty")
        ends.check_sh(probe, "--until-probe")
        ends.check_not_trivial(probe, "--until-probe")
        new.update(probe=probe, until_task=None, expires=now + PROBE_END_S if not expires else
                   float(expires) if isinstance(expires, (int, float)) else ends.parse_expires(expires, now, where=where))
    elif until_task:
        new.update(probe=None, until_task=int(until_task), expires=now + PROBE_END_S)
    elif expires:   # the time alone: its until-probe or until-task stays unless --expires-only drops it
        new.update(expires=float(expires) if isinstance(expires, (int, float))
                   else ends.parse_expires(expires, now, where=where))
        if expires_only:
            new.update(probe=None, until_task=None)
    if auto_undo is not None:
        new["auto_undo"] = bool(auto_undo)
    if order_end:
        cur = next((c for c in _read(LEDGER, {}).get("changes", []) if isinstance(c, dict) and c.get("id") == cid), None)
        if cur is None:
            raise ValueError(f"no machine change #{cid}")
        new["order_end"] = check_order_end(project, cur.get("user_msg"), now=now, where=where,
                                           made=cur.get("since", cur.get("added")),
                                           **order_end)
    if undo_on:
        new.update(undo_on=undo_on_alias(undo_on), undo_on_by=_undo_on_by(by))
    if not new:
        raise ValueError("say what to change: --what, --undo, --expires, --until-probe, --until-task, --auto-undo, "
                         "--order-ends or --undo-on")
    if "probe" in new and project is not None:   # not for an id the locked read below refuses anyway
        cur = next((c for c in _read(LEDGER, {}).get("changes", []) if isinstance(c, dict) and c.get("id") == cid), None)
        if cur and not cur.get("closed") and cur.get("kind") != POWER_CYCLE:
            check_probe_unmet(project, new["probe"], allow_met_probe, warn)
    fields = {"id": cid, "by": by, "at": now, "set": new, "reprobe": until_probe is not None,
              "expires_given": bool(expires)}
    try:
        return _edit(fields, where)
    except OSError as e:
        if queue is None or e.errno not in UNWRITABLE:
            raise
    cur = _edit(fields, where, dry=True)   # refuses here what the daemon would refuse (unknown, closed, no change)
    # keyed on the arguments and the entry's edits so far: a repeat queues nothing more, a later run edits anew
    given = {"id": cid, "by": by, "what": what, "undo": undo, "expires": expires, "until_probe": until_probe,
             "until_task": until_task, "auto_undo": auto_undo, "order_end": order_end, "undo_on": undo_on, "edits": len(cur.get("edits") or []),
             **({"expires_only": True} if expires_only else {})}
    return _queue(queue, "edit", fields, given)


def _edit(f: dict, where=None, dry: bool = False, request: str | None = None) -> dict:
    """Apply edit request `f` (edit_change's checked fields) to its entry under the lock; `dry`: only check
    it against the ledger as read now, unlocked, and write nothing. `request`: a queued request's id, kept in
    the edit it records, so the same request applied again is a no-op."""
    cid, by, now, new = int(f["id"]), f.get("by") or "", float(f.get("at") or time.time()), dict(f["set"])
    auto_undo = new.get("auto_undo")
    with contextlib.nullcontext() if dry else _locked():
        doc = _read(LEDGER, {"next": 1, "changes": []})
        c = next((c for c in doc.get("changes", []) if isinstance(c, dict) and c.get("id") == cid), None)
        if c is None:
            raise ValueError(f"no machine change #{cid}")
        if request and any(e.get("request") == request for e in c.get("edits") or [] if isinstance(e, dict)):
            return c   # applied already (a daemon killed before it removed the request)
        if c.get("closed") and not set(new) <= {"order_end", "undo_on", "undo_on_by"}:   # closing keeps a user-ordered undo refused
            raise ValueError(f"machine change #{cid} is closed; record a new one with `ttp machines change add`"
                             f" (only --order-ends or --undo-on may still go on it)")
        if c.get("kind") == POWER_CYCLE and set(new) - {"what"}:
            raise ValueError(f"machine change #{cid} is a planned power cycle: only --what can change; "
                             f"close it and record a new one for another time")
        if c.get("kind") == POWER_CYCLE and auto_undo:
            raise ValueError(f"machine change #{cid} is a planned power cycle: it has no undo to run")
        if c.get("auto_undo_claim") and {"undo", "auto_undo"} & set(new):
            raise ValueError(f"machine change #{cid}: its auto-undo is running (claimed "
                             f"{ends.shown(float(c['auto_undo_claim'].get('at') or now), where)}); edit it once it ended")
        if new.get("auto_undo", c.get("auto_undo")) and ({"undo", "auto_undo", "probe", "until_task"} & set(new)):
            check_auto_undo(new.get("undo", c.get("undo")), new.get("probe", c.get("probe")),
                            new.get("until_task", c.get("until_task")))
        reprobe = bool(f.get("reprobe")) and new["probe"] == c.get("probe")
        if reprobe:   # the same until-probe again keeps its end (unless --expires gives one) but starts afresh
            del new["probe"]
            if not f.get("expires_given"):
                del new["expires"]
        was = {k: c.get(k) for k, v in new.items() if (bool(c.get(k)) if k == "auto_undo" else c.get(k)) != v}
        if reprobe:
            was["probe_passed"] = c.get("probe_passed")
        if not was:
            raise ValueError(f"machine change #{cid} already says that: nothing to change")
        if dry:
            return c
        for k in set(was) & set(new):
            c[k] = new[k]
        if c.get("auto_undo") is False:
            del c["auto_undo"]
        if "expires" in was or reprobe or {"undo", "auto_undo"} & set(was):
            for k in AUTO_UNDO_STATE:   # a new undo or end gets its tries afresh (its runs stay in the history)
                c.pop(k, None)
        if "order_end" in was:   # a new order end is judged afresh
            c.pop("order_ended_at", None)
            c.pop("order_end_evidence", None)
        if "expires" in was:
            c.pop("renew_span", None)   # the next auto-renewal measures the new span
        if "expires" in was or reprobe:
            # a time-only edit (no end kind named) keeps the result of the end it kept (its probe's pass, its task's end)
            kept = "expires" in was and not reprobe and not {"probe", "until_task"} & set(new) \
                and bool(c.get("probe") or c.get("until_task"))
            for k in ("page",) if kept else ("probe_passed", "probe_job_failed", "probe_out", "task_ended",
                                             "task_status", "page"):
                c.pop(k, None)
            c["page_from"] = now   # a new page episode: its pages get ids of their own, not the delivered ones'
        c.setdefault("edits", []).append({"at": now, "by": by, "was": was, **({"request": request} if request else {})})
        _write(LEDGER, doc)
        return c


def overdue(c: dict, now: float | None = None, where=None) -> str:
    """Why entry `c` is overdue ("" when it is not)."""
    now = time.time() if now is None else now
    if c.get("closed") or c.get("kind") == POWER_CYCLE:   # a power cycle has nothing to undo: it closes itself
        return ""
    if trivial_probe(c):   # a pass of a probe that always exits 0 says nothing: its end is only its time
        pass
    elif c.get("probe_job_failed"):
        return f"the detached job its until-probe waits on ended but failed ({c['probe_job_failed'] if isinstance(c['probe_job_failed'], str) else 'probe exit ' + str(c['probe_job_failed'])})"
    elif c.get("probe_passed"):
        return "its until-probe passed"
    if c.get("task_ended"):
        return str(c.get("task_end_why") or f"its until-task #{c.get('until_task')} ended")
    if float(c.get("expires") or 0) <= now:
        return f"expired {ends.shown(float(c['expires']), where)}"
    return ""


def expects_now(c: dict, now: float | None = None) -> list[str]:
    """What entry `c` expects at `now`: nothing once it is closed or overdue, and for a power-cycle intent
    nothing outside POWER_CYCLE_LEAD_S before its time until its end, so it never quiets an outage
    days before the cycle, or after it when nobody closed it. A drain's `hold_from` does not widen this:
    the drain moves the time to the cycle once it records it (hostcycle.cycle_now)."""
    now = time.time() if now is None else now
    if c.get("closed") or overdue(c, now):
        return []
    if c.get("kind") == POWER_CYCLE:
        at = float(c.get("at") or 0)
        if not at - POWER_CYCLE_LEAD_S <= now < float(c.get("expires") or at + POWER_CYCLE_AFTER_S):
            return []
    return [str(x) for x in c.get("expects") or []]


def _ellipsize(text: Any, n: int) -> str:
    s = " ".join(str(text or "").split())
    return s if len(s) <= n else s[:max(n - 1, 0)].rstrip(" ,;:") + "…"


def trivial_probe(c: dict) -> bool:
    """Whether open entry `c` waits on an until-probe that always exits 0 (ends.always_succeeds). One stored
    before add and edit refused them never ends the entry: Probes reports it instead of running it."""
    return bool(c.get("probe")) and not c.get("closed") and ends.always_succeeds(c["probe"])


# An undo that does nothing: empty, `true`, `:`, or `none` (any case) alone or followed by `:`, `;`, `-` or
# whitespace and a reason (`none: nothing left to undo`). Nothing else, not `true && x` nor `none_cleanup.sh`.
NOOP_UNDO = re.compile(r"(?:true|:|(?i:none)(?:[:;\s-].*)?)?", re.S)
AUTO_CLOSE = "auto-close"   # closed_by of an entry route closed itself: f"{AUTO_CLOSE}: <rule>"


def change_risk(c: dict, m: dict | None = None) -> str:
    """Why expired change `c` is risky enough that its daily re-page turns high once unhandled USER_AFTER_S
    ("" when harmless); the rule is above _RISKY_RE. `m`: its machines.json entry (read when None)."""
    if noop_undo(c.get("undo")):
        return ""
    m = (machines.load().get(c.get("alias")) or {}) if m is None else m
    what, undo = str(c.get("what") or ""), str(c.get("undo") or "")
    hit = _RISKY_RE.search(f"{what} {undo}")
    if hit:
        return f"it touches {' '.join(hit.group(0).split())}"
    if _UNDO_RISKY_RE.search(undo):
        return "its undo starts or restarts a service"
    if alerts.serving_machine(m):
        return "its machine serves live traffic"
    if _HARMLESS_RE.search(f"{what} {undo}"):
        return ""
    others = sorted({m.get("recovery_owner"), m.get("recovery_fallback")} - {None, "", c.get("by")})
    return f"it is unclassified on a machine shared with {', '.join(others)}" if others else ""


def noop_undo(undo: Any) -> bool:
    """Whether undo command `undo` does nothing (NOOP_UNDO, after trimming whitespace)."""
    return isinstance(undo, str) and NOOP_UNDO.fullmatch(undo.strip()) is not None


# Kinds whose --expires is a backstop end: past it the undo is due whatever the until-probe says (a spill
# host's quarantine ends after checkspill.QUARANTINE_MAX_S even if no known-good run passed there).
EXPIRY_UNDO_KINDS = ("spill_quarantine",)


def _due(c: dict, now: float) -> str:
    """Why open entry `c`'s undo is due with nobody paged ("" when it is not): its until-probe passed
    PROBE_PASSES times in a row (never a probe that always exits 0, nor a pass whose job failed), or it has no
    until-probe or until-task and its time passed. A still failing, broken or timed out probe never makes it
    due, even past its --expires, except for an EXPIRY_UNDO_KINDS entry, due once its time passed."""
    if c.get("closed") or c.get("kind") == POWER_CYCLE:
        return ""
    if c.get("kind") in EXPIRY_UNDO_KINDS and c.get("expires") and float(c["expires"]) <= now:
        return "expired"
    if c.get("probe"):
        ok = c.get("probe_passed") and not c.get("probe_job_failed") and not trivial_probe(c)
        return f"until-probe passed {PROBE_PASSES} times" if ok else ""
    if c.get("until_task"):
        return ""
    return "expired" if float(c.get("expires") or 0) <= now else ""


def _original_span(c: dict) -> float:
    """Entry `c`'s original span: creation, or its last time edit, to its first end (kept in c["renew_span"]
    once renewed, so trimmed renewal records never change it)."""
    if c.get("renew_span"):
        return float(c["renew_span"])
    edits = [float(e["at"]) for e in c.get("edits") or [] if isinstance(e, dict) and "expires" in (e.get("was") or {})]
    start = max(edits or [float(c.get("added") or 0)])
    first = float(((c.get("auto_renewed") or [{}])[0]).get("from") or c.get("expires") or start)
    return max(60.0, first - start)


def renew_span(c: dict) -> float:
    """One auto-renewal of entry `c` (Probes._renew): its original span, never more, and at most
    routinedefault.RENEW_MAX_S."""
    from . import routinedefault as rd
    return min(_original_span(c), float(rd.RENEW_MAX_S))


def renew_lead(c: dict) -> float:
    """How close to its expiry entry `c` may be renewed: a tenth of its original span, RENEW_LEAD_MIN_S to
    RENEW_LEAD_MAX_S, and never more than one renewal (a short one is not renewed every tick)."""
    return min(max(_original_span(c) / 10, RENEW_LEAD_MIN_S), RENEW_LEAD_MAX_S, renew_span(c))


def auto_close_rule(c: dict, now: float) -> str:
    """The rule that closes open entry `c` with no page ("" when none does): its undo is a no-op and it is
    due (_due), or its project's daemon saw its until-task done, failed or cancelled (task_status; never a
    task it could not resolve, which pages as before)."""
    if not noop_undo(c.get("undo")):
        return ""
    due = _due(c, now)
    if not due and c.get("until_task") and c.get("task_ended") and c.get("task_status") in TERMINAL_TASK_STATES \
            and not c.get("closed"):
        due = f"its until-task #{c['until_task']} is {c['task_status']}"
    return f"no-op undo, {due}" if due else ""


# Auto-undo (module doc): the recording project's daemon runs an --auto-undo entry's undo once it is due.
AUTO_UNDO = "auto-undo"         # closed_by of an entry its auto-undo closed; closed_why "auto-undo ok"
AUTO_UNDO_TIMEOUT_S = 300       # an undo still running after this is killed, its whole process group
AUTO_UNDO_TRIES = 3             # runs that exit 1, 75 or 255 (not yet, in use, host unreachable) before a page
AUTO_UNDO_RETRY_RCS = (1, 75, 255)
AUTO_UNDO_TAIL_CHARS = 2000     # of each run's output, kept in its history
AUTO_UNDO_PAGE_TAIL_CHARS = 600   # of the last run's output, quoted in the page
AUTO_UNDO_RUNS_KEPT = 10        # history entries kept per change
# the per-episode state an edit of the undo or the end clears (the run history stays)
AUTO_UNDO_STATE = ("auto_undo_claim", "auto_undo_tries", "auto_undo_next", "auto_undo_failed")


def check_auto_undo(undo: Any, probe: Any = None, until_task: Any = None) -> None:
    """Refuse --auto-undo for an undo that does nothing (the auto-close covers it), one that kills by name or
    pattern (killscan: unattended, it could end other projects' work), an until-probe that always exits 0
    (it would run the undo at once, while the change is still in use), or an until-task end (never due
    unpaged: _due)."""
    if noop_undo(undo):
        raise ValueError("--auto-undo needs an undo that does something: a no-op undo (empty, `true`, `:` or "
                         "`none: <why>`) already closes itself once its end passes")
    from . import svcscan
    hits = svcscan.kill_scan(str(undo))
    if hits:
        raise ValueError(f"--auto-undo refuses an undo that kills by name or pattern ({hits[0][1]}: "
                         f"`{hits[0][2][:120]}`): run unattended, it could end other work; kill by a recorded pid, "
                         f"or leave out --auto-undo and undo it yourself")
    if probe and ends.always_succeeds(str(probe)):
        raise ValueError("--auto-undo needs an until-probe that can say \"not yet\": this one always exits 0, so "
                         "the undo would run at once; end the test with `|| exit 1`")
    from . import ruleguard
    if why := ruleguard.undo_refusal(str(undo)):
        raise ValueError(f"--auto-undo refuses this undo, which the daemon would run unattended: {why}")
    if until_task:
        raise ValueError("--auto-undo runs once an --until-probe passed or an --expires passed; an --until-task "
                         "end is paged instead: give the entry one of those ends, or leave out --auto-undo")


def auto_undo_due(c: dict, now: float) -> str:
    """Why open entry `c`'s auto-undo should run now ("" when not): it has --auto-undo, a real undo, is due
    (_due), has not given up (auto_undo_failed) and no retry waits (auto_undo_next)."""
    if not c.get("auto_undo") or c.get("auto_undo_failed") or noop_undo(c.get("undo")):
        return ""
    if float(c.get("auto_undo_next") or 0) > now:
        return ""
    return _due(c, now)


def auto_undo_waits(c: dict, now: float) -> bool:
    """Whether route leaves overdue entry `c` to its project's auto-undo (no page): it runs, or it is still due
    (a retry waits only while it is), and has not given up. One no longer due (its until-probe says "not yet"
    again) is paged as any overdue entry."""
    if not c.get("auto_undo") or c.get("auto_undo_failed") or c.get("closed") or noop_undo(c.get("undo")):
        return False
    return bool(c.get("auto_undo_claim") or _due(c, now))


def auto_undo_paused(c: dict, p, now: float) -> str:
    """Why `c`'s auto-undo must wait ("" when it may run): a known outage of its machine, a machine-wide hold,
    or a pause of a resource on it (this project's own, or a shared one)."""
    from . import fleethold, shared
    from . import responsibilities as rs
    alias = c.get("alias") or ""
    o = outages(now).get(alias)
    if o:
        return f"known outage of {alias}: {o.get('why')}"
    if fleethold.active().get(alias):
        return f"{alias} is held machine-wide"
    on = on_machine(alias)
    db = getattr(p, "db", None)
    for res in sorted((db.paused_resources() if db is not None else {}) or {}):
        if on(res):
            return f"resource {res} is paused"
    for res in sorted(rs._shared_resources(alias)):
        if shared.read_pause(res):
            return f"shared resource {res} is paused"
    return ""


def change_line(c: dict, now: float | None = None, where=None, clip: int | None = None) -> str:
    """Entry `c` on one line. `clip`: at most about that many characters (the coordinator digest): the
    reason is cut first, then a long undo, probe or overdue cause, so the id, alias, author, the start of
    the reason, the undo and the end always show."""
    late = overdue(c, now, where)
    part = (lambda t: _ellipsize(t, CLIP_PART_CHARS)) if clip else str
    end = f"until-probe `{part(c['probe'])}`, at the latest {ends.shown(c['expires'], where)}" if c.get("probe") \
        else f"until task #{c['until_task']} ends, at the latest {ends.shown(c['expires'], where)}" \
        if c.get("until_task") else f"ends {ends.shown(c['expires'], where)}"
    by = c.get("by", "?") + (f" #{c['task']}" if c.get("task") else "")
    end += f"; expects {', '.join(c['expects'])}" if c.get("expects") else ""
    end += "; a test" if c.get("test") else ""
    end += ("; auto-undo" + (f" gave up: {part(c['auto_undo_failed'].get('why'))}" if c.get("auto_undo_failed")
                             else "")) if c.get("auto_undo") else ""
    end += (f"; its until-probe always exits 0, so it never ends this: fix it with `ttp machines change edit "
            f"{c['id']} --until-probe '<test> || exit 1'`") if trivial_probe(c) else ""
    end += f"; backdated to {ends.shown(c['since'], where)}" if isinstance(c.get("since"), (int, float)) else ""
    head, tail = f"#{c['id']} {c['alias']}: ", (f" (by {by}; undo: `{part(c['undo'])}`; {end})"
                                                + (f" OVERDUE: {part(late)}" if late else ""))
    what = _ellipsize(c["what"], max(clip - len(head) - len(tail), CLIP_WHAT_MIN)) if clip else c["what"]
    return head + what + tail


# conditions ---------------------------------------------------------------------------------------

def report(by: str, alias: str, condition: str, text: str = "", grace_s: float | None = None,
           cleared: bool = False, now: float | None = None, known: str | None = None,
           escalate: str | None = None, not_after: float | None = None) -> bool:
    """A co-tenant `by` sees `alias` `condition` (down, held or a named machine fact), or no longer does
    (`cleared`). `known`: why
    the reporter knows the fault (its heal check's known_fault); "" says it does not, None keeps it.
    `escalate`: who the reporting heal check escalates to ("coordinator" takes the user's page).
    With `cleared`, `not_after` removes only a record last reported strictly before that time, checked under
    the same lock as the removal. A missing-wrapper fact (WRAP_MISSING) is kept for any spill host, listed in
    `ttp machines` or not. False only for an unknown condition, or another condition on an unlisted machine."""
    now = time.time() if now is None else now
    wrap = condition.startswith(WRAP_MISSING)
    if (condition not in CONDITIONS and not wrap) or (not wrap and alias not in machines.load()):
        return False
    key = f"{alias}:{condition}"
    with _locked():
        doc = _read(ROUTES, {"conditions": {}})
        conds = doc.setdefault("conditions", {})
        if cleared:
            current = conds.get(key) or {}
            if current and not_after is not None and float(current.get("last") or 0) >= not_after:
                return True
            if conds.pop(key, None) is None:
                return True
        else:
            c = conds.setdefault(key, {"alias": alias, "condition": condition, "first": now, "seen_by": []})
            c.update(last=now, text=_squashed(text) or c.get("text", ""),
                     grace_s=float(grace_s if grace_s is not None else c.get("grace_s", GRACE_S)))
            if by not in c["seen_by"]:
                c["seen_by"].append(by)
            if known is not None:
                kb = c.setdefault("known_by", {})
                if _squashed(known):
                    kb[by] = _squashed(known)
                else:
                    kb.pop(by, None)
            if escalate is not None:
                eb = c.setdefault("escalate_by", {})
                if escalate == "coordinator":
                    eb[by] = escalate
                else:
                    eb.pop(by, None)
        _write(ROUTES, doc)
    return True


def conditions() -> dict[str, dict]:
    return _read(ROUTES, {"conditions": {}}).get("conditions", {})


def wrapper_conditions(alias: str) -> dict[str, dict]:
    """The informational missing-wrapper facts of one host, independently keyed by wrapper."""
    prefix = f"{alias}:{WRAP_MISSING}"
    return {k: c for k, c in conditions().items() if k.startswith(prefix)}


# known outages ------------------------------------------------------------------------------------

def set_outage(alias: str, why: str, by: str, expires: Any, owner: str = "", now: float | None = None,
               covers: Any = None, where=None, queue: Path | None = None, end_when: str = "") -> dict:
    """Record that `alias` is out for a known reason (a hardware repair) until `expires`: nobody is paged
    about it meanwhile. `by`: the project recording it; each project keeps its own entry per machine (module
    doc: Known outages), so this replaces only `by`'s. `owner`: who has the repair, often a human or an
    external ticket. `covers`: the parts it explains (OUTAGE_COVERS, or a service by name), stored for
    co-tenant watchers and heal checks; none: the whole machine. `where`: the zone a zone-less `expires` is
    read in (ends.parse_expires). `end_when`: a read-only probe (exit 0 = over): while it still fails near
    the end, the entry extends by OUTAGE_STEP_S, at most OUTAGE_MAX_S in all (Probes._outages); it ends once
    the probe passes. Returns the entry. `queue`: as add_change's (op `outage`; the request is returned, with
    `queued`)."""
    now = time.time() if now is None else now
    if alias not in machines.load():
        raise ValueError(f"no machine {alias!r} in `ttp machines list`")
    why = _squashed(why)
    if not why:
        raise ValueError("say why the machine is out")
    if not expires:
        raise ValueError("give an end: --expires <delay or time>")
    parts = outage_covers(covers)
    by = _squashed(by, 120) or "user"
    rec = {"why": why, "owner": _squashed(owner, 120), "by": by, "since": now,
           "until": ends.parse_expires(expires, now, where=where)}
    if parts:
        rec["covers"] = parts
    if end_when and end_when.strip():
        if ends.always_succeeds(end_when):
            raise ValueError("--end-when always exits 0, so it would end the outage at once")
        rec["probe"] = end_when.strip()
    try:
        return _set_outage(alias, by, rec)
    except OSError as e:
        if queue is None or e.errno not in UNWRITABLE:
            raise
    given = {"alias": alias, "expires": expires, **{k: v for k, v in rec.items() if k not in ("since", "until")}}
    return _queue(queue, "outage", {"alias": alias, "by": by, "rec": rec}, given)


def _set_outage(alias: str, by: str, rec: dict) -> dict:
    """Store `by`'s outage entry `rec` on `alias` under the lock (the same entry again changes nothing)."""
    with _locked():
        doc = _read(ROUTES, {"conditions": {}})
        got = outage_entries(rec["since"], doc)
        got.setdefault(alias, {})[by] = rec
        _store_outages(doc, got)
        _write(ROUTES, doc)
    return rec


def outage_covers(covers: Any) -> list[str]:
    """`covers` (a list, or comma-separated words): the OUTAGE_COVERS in that order, then service names."""
    if isinstance(covers, str):
        covers = [covers]
    words = {w.strip().lower() for c in (covers or []) for w in str(c).split(",") if w.strip()}
    bad = sorted(w for w in words - set(OUTAGE_COVERS) if not COVER_NAME.fullmatch(w))
    if bad:
        raise ValueError(f"--covers takes {', '.join(OUTAGE_COVERS)} or a service's name (one word); "
                         f"not {', '.join(bad)}")
    return [c for c in OUTAGE_COVERS if c in words] + sorted(words - set(OUTAGE_COVERS))


def clear_outage(alias: str, by: str | None = None, now: float | None = None, queue: Path | None = None) -> bool | dict:
    """End `by`'s outage entry on `alias` (None: every project's). Whether one was open. `queue`: as
    add_change's: an open one, or one still queued in `queue` (op `outage`), is queued to clear (op
    `outage_clear`, at `now`: it never ends an outage begun later) and the request returned, with `queued`;
    a queued one is withdrawn (its request ids in `withdrawn`)."""
    now = time.time() if now is None else now
    try:
        return _clear_outage(alias, by, now)[0]
    except OSError as e:
        if queue is None or e.errno not in UNWRITABLE:
            raise
    mine = outage_entries(now).get(alias) or {}
    fields = {"alias": alias, "by": by, "at": now}
    queued = pending(queue)
    sets = [r for r in queued if r.get("op") == "outage" and r["fields"].get("alias") == alias
            and (by is None or r["fields"].get("by") == by)]
    again = any(r["queued"] == request_id("outage_clear", fields) for r in queued)   # a repeat: re-dated only
    if not sets and not again and (not mine or (by is not None and by not in mine)):
        return False
    for r in sets:
        Path(queue, REQUESTS, r["queued"] + ".json").unlink(missing_ok=True)
    # queued even when only a queued one was open: the daemon may have recorded it meanwhile
    req = _queue(queue, "outage_clear", fields, fresh=True)
    return {**req, "withdrawn": [r["queued"] for r in sets]}


def _clear_outage(alias: str, by: str | None, now: float, before: float | None = None) -> tuple[bool, list[str]]:
    """End `by`'s outage entry on `alias` (None: every project's): whether one was ended, and the projects
    whose entry stays because it began after `before` (a queued clear's time)."""
    with _locked():
        doc = _read(ROUTES, {"conditions": {}})
        got = outage_entries(now, doc)
        mine = got.get(alias) or {}
        if not mine or (by is not None and by not in mine):
            return False, []
        named = [b for b in mine if by is None or b == by]
        newer = [b for b in named if before is not None and float(mine[b].get("since") or 0) > before]
        if len(newer) == len(named):
            return False, newer
        for b in set(named) - set(newer):
            mine.pop(b)
        if not mine:
            got.pop(alias)
        _store_outages(doc, got)
        _write(ROUTES, doc)
    return True, newer


def outage_entries(now: float | None = None, doc: dict | None = None) -> dict[str, dict[str, dict]]:
    """{alias: {project: entry}} of the known outages not yet past their end, each project's on its own.
    The routes file keeps them in OUTAGE_ENTRIES and, for co-tenants on an older runtime, one merged record
    per machine in "outages" (merged_outage, marked by its "entries"). A record there without that mark was
    written by an older runtime (or before entries existed): it is that project's entry, so a single old
    record migrates without loss. A machine missing from "outages" was cleared by an older runtime."""
    now = time.time() if now is None else now
    doc = doc if doc is not None else _read(ROUTES, {"conditions": {}})
    legacy = doc.get("outages") or {}
    stored = doc.get(OUTAGE_ENTRIES) or {}
    out: dict[str, dict[str, dict]] = {}
    for alias, o in legacy.items():
        if not isinstance(o, dict):
            continue
        mine = {by: dict(e) for by, e in (stored.get(alias) or {}).items() if isinstance(e, dict)}
        if "entries" not in o and o.get("why"):
            mine[str(o.get("by") or "user")] = {k: v for k, v in o.items() if k != "entries"}
        mine = {by: e for by, e in mine.items() if float(e.get("until") or 0) > now}
        if mine:
            out[alias] = mine
    return out


def merged_outage(entries: dict[str, dict]) -> dict:
    """One machine's open entries as one record, for readers of a single outage: out until the last ends,
    since the first began; the reason and recording projects of each; the first owner given; covers only
    what every entry explains together (an entry without covers: the whole machine). "entries": each entry
    with its project, earliest first."""
    es = sorted(entries.values(), key=lambda e: (float(e.get("since") or 0), str(e.get("by") or "")))
    if len(es) == 1:
        rec = dict(es[0])
    else:
        rec = {"why": "; ".join(f"{e.get('by') or '?'}: {e.get('why') or ''}" for e in es),
               "owner": next((e["owner"] for e in es if e.get("owner")), ""),
               "by": ", ".join(str(e.get("by") or "?") for e in es),
               "since": min(float(e.get("since") or 0) for e in es),
               "until": max(float(e.get("until") or 0) for e in es)}
        if all(e.get("covers") for e in es):
            rec["covers"] = outage_covers([c for e in es for c in e["covers"]])
    rec["entries"] = [dict(e) for e in es]
    return rec


def _store_outages(doc: dict, got: dict[str, dict[str, dict]]) -> None:
    doc[OUTAGE_ENTRIES] = got
    doc["outages"] = {a: merged_outage(es) for a, es in got.items()}


def outages(now: float | None = None, doc: dict | None = None) -> dict[str, dict]:
    """{alias: merged record (merged_outage)} of the machines with a known outage not yet past its end: out
    while any project's entry is open."""
    return {a: merged_outage(es) for a, es in outage_entries(now, doc).items()}


def outage_line(alias: str, o: dict, where=None) -> str:
    """One machine's known outage on one line; with entries from several projects, each with its project,
    owner, covers and end."""
    def one(e: dict) -> str:
        owner = f"; owner: {e['owner']}" if e.get("owner") else ""
        owner += f"; covers: {', '.join(e['covers'])}" if e.get("covers") else ""
        return f"until {ends.shown(e['until'], where)} (by {e.get('by') or '?'}{owner}): {e['why']}"
    es = o.get("entries") or []
    if len(es) > 1:
        return f"{alias}: known outages from {len(es)} projects: " + "; ".join(one(e) for e in es)
    return f"{alias}: known outage {one(es[0] if es else o)}"


def on_machine(alias: str) -> Callable[[str], bool]:
    """Whether a resource name is on machine `alias` (names it, or its hostname)."""
    from . import responsibilities as rs
    rec = machines.load().get(alias) or {}
    needles = [alias] + ([str(rec["hostname"])] if rec.get("hostname") else [])
    return lambda res: any(rs._names(n, res) for n in needles)


def project_dbs():
    """(name, base, db) for each project on this host, its database opened read-only and closed
    once the caller moves on: db is None when the project has none, the error when it cannot be
    opened. Every reader of all projects' tasks or schedules (`_demand`, heldwork) walks this."""
    from . import globalcap
    from . import responsibilities as rs
    for name, base in rs._projects(project.hostname()):
        path = base / "state" / "project.db"
        if not path.is_file():
            yield name, base, None
            continue
        try:
            db = rs.ReadOnly(globalcap.connect_ro(path))
        except Exception as e:
            yield name, base, e
            continue
        try:
            yield name, base, db
        finally:
            db.close()


def tasks_on(db, on: Callable[[str], bool]) -> list[tuple[dict, list[str]]]:
    """Each open task in `db` with the resources it uses that `on` (on_machine) puts on the machine."""
    from .coordinator import task_resources
    from .db import OPEN_TASKS
    out = []
    for t in db.q(f"SELECT id, title, status, labels FROM tasks WHERE {OPEN_TASKS}"):
        if hit := sorted(r for r in task_resources(t) if on(r)):
            out.append((t, hit))
    return out


def _demand(alias: str, reporters: list[str]) -> dict[str, list[str]]:
    """Read-only, from every project on this machine: the open tasks that use a resource on `alias`
    ("need"), and the pauses of resources on it ("paused", "user": set by the user). A reporter that
    cannot be read from here counts as needing it."""
    from . import shared
    from . import responsibilities as rs
    from .db import PAUSED_RESOURCES_KEY
    on = on_machine(alias)
    out: dict[str, list[str]] = {"need": [], "paused": [], "user": [], "shared": []}
    seen = set()
    for name, _base, db in project_dbs():
        seen.add(name)
        if db is None:
            continue
        if isinstance(db, Exception):
            out["need"].append(f"{name} (its state cannot be read)")
            continue
        try:
            pz = db.kv(PAUSED_RESOURCES_KEY, {}) or {}
            pz = pz if isinstance(pz, dict) else {}
            for res, v in sorted(pz.items()):
                if on(res):
                    out["user" if isinstance(v, dict) and v.get("by") == "user" else "paused"].append(f"{name} {res}")
            for t, hit in tasks_on(db, on):
                for res in hit:
                    if res not in pz and not shared.read_pause(res):
                        out["need"].append(f"{name} #{t['id']} ({res})")
        except Exception as e:
            out["need"].append(f"{name} (its state cannot be read: {type(e).__name__})")
    for alias_res in sorted({r for r in rs._shared_resources(alias)}):
        sp = shared.read_pause(alias_res)
        if sp:
            out["user" if sp.get("by") == "user" else "shared"].append(f"shared {alias_res}")
    out["need"] += [f"{who} (not readable from here)" for who in reporters if who not in seen]
    return out


def _outage_why(o: dict) -> str:
    return (f"known outage until {ends.shown(o['until'])}"
            + (f", owned by {o['owner']}" if o.get("owner") else "") + f": {o['why']}")


def _hold_why(hold: dict) -> str:
    return (f"held machine-wide (hold {hold.get('id')}) by {hold.get('project')}"
            + (" for the user" if hold.get("by") == "user" else "")
            + (f": {hold['reason']}" if hold.get("reason") else ""))


def no_ssh(names, now: float | None = None) -> dict[str, str]:
    """{name: why} for each of `names` (a machine alias, host name or resource on one) the harness makes no ssh
    to at all: its machine is held for every project (a fleet hold, as `ttp lock` reads it), out whole (a
    known outage without covers), or the name itself is paused for every project (a shared pause). Reach
    probes, spill checks and access bridges skip it; it shows as held, not probed."""
    from . import fleethold, shared
    closed = [(a, _hold_why(h)) for a, h in sorted(fleethold.active().items())]
    closed += [(a, _outage_why(o)) for a, o in sorted(outages(now).items()) if not o.get("covers")]
    ons = [(on_machine(a), why) for a, why in closed]
    out = {n: why for n in names for why in [next((w for on, w in ons if on(n)), "")] if why}
    return out | {n: f"paused for every project: {sp.get('reason') or 'no reason given'}" for n in names
                  if n not in out and (sp := shared.read_pause(n))}


def _paused_why(d: dict[str, list[str]]) -> str:
    """A user pause, or a shared pause for every project, from _demand; "" when neither."""
    if d["user"]:
        return f"the user paused {', '.join(d['user'])}"
    if d["shared"]:
        return f"paused for every project: {', '.join(d['shared'])}"
    return ""


def change_quiet(alias: str, now: float, doc: dict | None = None) -> str:
    """Why an overdue change on `alias` escalates past its own project no further ("" when it does): a known
    outage, a machine-wide hold, or a resource on it paused by the user or for every project (quiet_reason's
    cross-project reasons; module doc: the change ledger)."""
    from . import fleethold
    o = outages(now, doc).get(alias)
    if o:
        return _outage_why(o)
    hold = fleethold.active().get(alias)
    if hold:
        return _hold_why(hold)
    return _paused_why(_demand(alias, []))


ALLOWS = ("reset", "power", "device")   # what `--allows` on a change can permit (the `allows` field)


def device_refusal(alias: str, kind: str, now: float | None = None) -> str:
    """"" when an open, unexpired change on `alias` has `kind` (one of ALLOWS) in its `allows` field and
    nothing holds the machine (marked out of service, a machine-wide hold, a pause of a resource on it); else why
    not. The entry's free text is never read (devguard.py)."""
    from . import fleethold
    now = time.time() if now is None else now
    if o := outages(now).get(alias):
        return _outage_why(o)
    if hold := fleethold.active().get(alias):
        return _hold_why(hold)
    d = _demand(alias, [])
    if paused := d["user"] + d["shared"] + d["paused"]:
        return f"a resource on it is paused: {', '.join(paused)}"
    if not any(kind in (c.get("allows") or ()) and float(c.get("expires") or 0) > now for c in changes({alias})):
        return (f"no open machine change on {alias} allows {kind}; record one first: "
                f"`ttp machines change add {alias} ... --allows {kind}`")
    return ""


def quiet_reason(c: dict, now: float, doc: dict | None = None) -> tuple[str, bool]:
    """(why condition `c` escalates no further, whether nobody is paged at all); ("", False) when it pages as
    usual (module doc: Quiet outages)."""
    alias, cond = c["alias"], c["condition"]
    o = outages(now, doc).get(alias)
    if o:
        return _outage_why(o), True
    for ch in changes({alias}):
        if cond in expects_now(ch, now):
            return f"expected from machine change #{ch['id']} by {ch.get('by')}: {ch['what']}", True
    from . import fleethold
    hold = fleethold.active().get(alias)
    if hold:   # like a user pause: the first target hears of it, nobody past it
        return _hold_why(hold), False
    d = _demand(alias, list(c.get("seen_by") or []))
    if _paused_why(d):
        return _paused_why(d), False
    known = c.get("known_by") or {}
    if known:
        return "known fault: " + "; ".join(f"{who}: {why}" for who, why in sorted(known.items())), False
    if not d["need"]:
        return "no open work uses it" + (f" (paused: {', '.join(d['paused'])})" if d["paused"] else ""), False
    return "", False


# who can act ---------------------------------------------------------------------------------------

def can_act(name: str, here: str | None = None) -> tuple[bool, str]:
    """Whether project `name` can take a page now, read-only from its own state: its daemon runs and
    ticks, it is not paused, and its coordinator is not logged out or failing. A project on another
    machine cannot be checked from here and counts as able; a name not in the registry cannot act."""
    from . import globalcap, overview
    here = here or project.hostname()
    entry = project.load_registry().get("projects", {}).get(name)
    if not isinstance(entry, dict):
        return False, "not a project of this user"
    if entry.get("host") and entry["host"] != here:
        return True, ""
    state = Path(entry.get("dir") or "") / project.FOLDER / "state"
    if not entry.get("dir") or not (state / "project.db").is_file():
        return False, "its state cannot be read"
    try:
        conn = globalcap.connect_ro(state / "project.db")
    except Exception:
        return False, "its state cannot be read"
    try:
        status, _ = overview._daemon(conn, state, here)
        if status != "running":
            return False, f"its daemon is {status}"
        paused = conn.execute("SELECT value FROM kv WHERE key='paused'").fetchone()
        if paused and paused[0] not in (None, "", "null", "false", "0"):
            return False, "it is paused"
        bad = conn.execute("SELECT key FROM alerts WHERE cleared IS NULL AND (key LIKE 'auth:%' OR key='coordinator') "
                           "LIMIT 1").fetchone()
        if bad:
            return False, "its coordinator is logged out" if bad[0].startswith("auth:") else "its coordinator is failing"
    except Exception as e:
        return False, f"its state cannot be read ({type(e).__name__})"
    finally:
        conn.close()
    return True, ""


def chain(alias: str, first: str | None = None) -> list[str]:
    m = machines.load().get(alias) or {}
    out = []
    for name in (first, m.get("recovery_owner"), m.get("recovery_fallback")):
        if name and name not in out:
            out.append(name)
    return out


def _ask_able(able: Callable[[str], tuple[bool, str]], who: str) -> tuple[bool, str]:
    """able(who); any answer that is not an (ok, why) pair counts as cannot act, as can_act answers for a
    name it does not know."""
    got = able(who)
    if isinstance(got, (tuple, list)) and len(got) == 2:
        return bool(got[0]), str(got[1] or "")
    return False, "not a project of this user"


def _page_step(page: dict, targets: list[str], now: float, able: Callable[[str], tuple[bool, str]],
               to_user: Callable[[], bool] | None = None) -> str | None:
    """Advance one item's page state; returns the target to page now, or None. `to_user` (an expired change's
    gate): False keeps the item at its last project instead of passing it to the user, judged again each round."""
    if "stage" not in page:
        if not targets and to_user is not None and not to_user():
            return None
        page.update(stage=0, at=now)
        return targets[0] if targets else USER
    stage = int(page["stage"])
    if stage >= len(targets):
        return None   # the user has it
    ok, why = _ask_able(able, targets[stage])
    if ok:
        page.pop("unable_since", None)
        page.pop("why", None)
    else:
        page.setdefault("unable_since", now)
        page["why"] = why
    if (not ok and now - page["unable_since"] >= UNAVAILABLE_S) or now - page["at"] >= REPAGE_S:
        if stage + 1 >= len(targets) and to_user is not None and not to_user():
            return None
        page.update(stage=stage + 1, at=now)
        page.pop("unable_since", None)
        return targets[stage + 1] if stage + 1 < len(targets) else USER
    return None


def _set_pending_page(page: dict, target: str, kind: str, key: str, alias: str, episode: float, text: str) -> None:
    """Record the page due for this step; it replaces one an earlier step left undelivered."""
    page["pending"] = {"target": target, "kind": kind, "key": key, "alias": alias, "stage": int(page["stage"]),
                       "id": f"{key}@{int(episode)}#{int(page['stage'])}", "text": text}


def _vouched(c: dict, targets: list[str], now: float,
             healthy: Callable[[str, str, float, str], list[str]]) -> tuple[str, list[str]] | None:
    """(project, its checks): the first project in the page chain, not itself reporting condition `c`, whose
    own heal check of the machine that observes that condition ran healthy and fresh; None when none does."""
    for who in targets:
        if who in c.get("seen_by", []):
            continue
        checks = healthy(who, c["alias"], now, c["condition"])
        if checks:
            return who, checks
    return None


def _task_host(c: dict, targets: list[str], able: Callable[[str], tuple[bool, str]]) -> str:
    """The project an outage task goes to: the fallback, else the first detecting project, that can act;
    else the fallback (or the first detector, else the owner) anyway."""
    owner = targets[0]
    rest = [t for t in targets[1:] if t != owner]
    seen = [s for s in c.get("seen_by") or [] if s != owner and s not in rest]
    for who in rest + seen:
        if _ask_able(able, who)[0]:
            return who
    return (rest + seen + [owner])[0]


def _task_step(c: dict, key: str, targets: list[str], page: dict, now: float,
               able: Callable[[str], tuple[bool, str]], b: dict, acts: list[dict],
               status: Callable[[str, str], str | None]) -> None:
    """Advance condition `c`'s outage task (outagetask.py): queue it once its owner cannot act, or did not
    record a recovery action within b['owner_s']; then, past its due time while open, one high page to its
    project, and past b['escalate_s'] more, one normal-severity user page (straight away when no project
    can act; to the reporter's coordinator when its heal check escalates there). A creating page still
    pending is never replaced."""
    task, owner = c.get("task"), targets[0]
    if task is None:
        ok, why = _ask_able(able, owner)
        if ok:
            if now - float(c["first"]) < b["owner_s"] or any(
                    a.get("alias") == c["alias"] and float(a.get("added") or 0) >= float(c["first"]) for a in acts):
                return
            why = (f"recovery owner {owner} recorded no recovery action (`ttp machines change add`) within "
                   f"{b['owner_s'] / 60:g} min of the outage's start")
        else:
            why = f"recovery owner {owner} cannot act: {why}"
        host, due = _task_host(c, targets, able), now + b["due_s"]
        paged = targets[:int(page.get("stage") or 0) + 1] if "stage" in page else []
        tried = (f"recovery page(s) to {', '.join(paged)}" if paged else "no recovery page yet") + \
            (f"; {page['why']}" if page.get("why") else "")
        rec = outagetask.record(c, key, why, tried, due)
        c["task"] = {"project": host, "at": now, "due": due, "label": rec["label"], "stage": 0,
                     "pending": {"target": host, "kind": outagetask.KIND, "key": f"machine:{key}",
                                 "alias": c["alias"], "stage": 0, "id": rec["label"], "outage": rec,
                                 "text": f"Machine {c['alias']} {c['condition']} since {ends.shown(c['first'])}: "
                                         f"{why}. A tracked outage task ({rec['label']}) is queued in {host}, "
                                         f"due {ends.shown(due)}."}}
        return
    stage, due = int(task.get("stage") or 0), float(task["due"])
    pend = task.get("pending")
    if stage >= 2 or now < due or (pend and pend.get("kind") == outagetask.KIND):
        return
    if outagetask.closed(status(task["project"], task["label"])):
        return
    late = f"Outage task {task['label']} in {task['project']} for machine {c['alias']} {c['condition']} " \
           f"(since {ends.shown(c['first'])}) is open past its due time {ends.shown(due)}"
    if stage == 0:
        target = next((w for w in [task["project"]] + list(c.get("seen_by") or []) if _ask_able(able, w)[0]), None)
        if target:
            task["stage"] = 1
            task["pending"] = {"target": target, "kind": outagetask.OVERDUE_KIND, "key": f"machine:{key}",
                               "alias": c["alias"], "stage": 1, "id": f"{task['label']}#overdue",
                               "severity": "high",
                               "text": f"{late}: check it and recover the machine now, or say who must act."}
            return
        tail = "; no project can act on it"   # nobody to wake: straight to the user, once
    elif now < due + b["escalate_s"]:
        return
    else:
        tail = f" by more than {b['escalate_s'] / 60:g} min"
    coordinators = [w for w in c.get("seen_by") or [] if (c.get("escalate_by") or {}).get(w) == "coordinator"]
    task["stage"] = 2
    task["pending"] = {"target": coordinators[0] if coordinators else USER, "kind": outagetask.OVERDUE_KIND, "key": f"machine:{key}",
                       "alias": c["alias"], "stage": 2, "id": f"{task['label']}#user", "severity": "normal",
                       "text": f"{late}{tail}."}

def _local_projects() -> set[str] | None:
    """The projects registered on this host (may_claim), or None when the registry cannot be read."""
    try:
        here = project.hostname()
        reg = project.load_registry().get("projects")
        return {n for n, e in reg.items() if isinstance(e, dict) and (not e.get("host") or e["host"] == here)}
    except Exception:
        return None


def may_claim(pend: dict, makers: list[str], claimer: str, here: set[str] | None,
              lists: Callable[[str], bool] | None = None) -> bool | None:
    """Whether daemon `claimer` may take pending page `pend`. A project's page: only that project's daemon,
    or any daemon when the project is not on this host (relayed with upstream.send). A user page: only the
    first of `makers` (the entry's maker, the machine's recovery owner, its fallback) registered on this host;
    with none of them here, a project whose charter lists the machine (`lists(alias)`); else None: nobody
    here may deliver it. `here` (_local_projects) None: the registry cannot be read, so only the target or
    the first maker may. An empty `claimer` (no project's daemon) takes every page."""
    if not claimer:
        return True
    target = pend.get("target")
    if here is None:
        return claimer == (target if target != USER else next(iter(makers), None))
    if target != USER:
        return target == claimer or target not in here
    local = [m for m in makers if m in here]
    if local:
        return claimer == local[0]
    try:
        if lists is not None and lists(str(pend.get("alias") or "")):
            return True
    except Exception:
        pass   # cannot be checked: delivered by none
    return None


class _Pager:
    """One routing pass: the pages due now, those `claimer` may deliver collected in `out`."""

    def __init__(self, now: float, able, claimer: str, healthy, quiet, budgets: dict, task_status, log, lists):
        self.now, self.able, self.claimer = now, able, claimer
        self.healthy, self.quiet, self.budgets, self.task_status = healthy, quiet, budgets, task_status
        self.log, self.lists = log, lists
        self.here = _local_projects()
        self.out: list[dict] = []

    def claim(self, page: dict, makers: list[str]) -> None:
        pend = page.get("pending")
        if not pend or self.now - float(pend.get("claimed") or 0) < CLAIM_S:
            return
        ok = may_claim(pend, makers, self.claimer, self.here, self.lists)
        if ok is None:   # a user page no project on this host may deliver: kept, logged once, in `ttp status`
            if not pend.get("orphan"):
                pend["orphan"] = self.now
                self.log(f"page {pend.get('id')} for the user on {pend.get('alias')}: "
                         f"{', '.join(makers) or 'no maker or recovery owner'} not registered on this host, so only a "
                         "project whose charter lists the machine may deliver it; kept until one does, in `ttp status`")
            return
        if ok:
            pend.pop("orphan", None)
            pend.update(claimed=self.now, claimed_by=self.claimer)
            self.out.append({k: v for k, v in pend.items() if k not in ("claimed", "claimed_by", "orphan")})

    def settle_task(self, c: dict, targets: list[str]) -> None:
        # A held or quiet condition escalates no further; a queued task still reaches its project.
        task = c.get("task") or {}
        if (task.get("pending") or {}).get("kind") == outagetask.OVERDUE_KIND:
            task.pop("pending")
        self.claim(task, targets)

    def conditions(self, doc: dict, acts: list[dict]) -> None:
        conds = doc.setdefault("conditions", {})
        for key, c in list(conds.items()):
            if self.now - float(c.get("last") or 0) >= CONDITION_GONE_S:
                del conds[key]
                continue
            targets = chain(c["alias"])
            if c.get("condition") in CONDITIONS and targets \
                    and self.now - float(c["first"]) >= float(c.get("grace_s", GRACE_S)):
                self.condition(key, c, targets, doc, acts)

    def held_note(self, key: str, c: dict, page: dict, who: str, checks: list[str]) -> None:
        nid = f"machine:{key}@{int(float(c['first']))}#held"
        why = ("likely the reporting project's own route problem" if c["condition"] == "down"
               else "the reporting project's reading likely differs or is stale")
        if page.get("noted") != nid and not page.get("pending"):
            page["noted"] = nid
            page["pending"] = {
                "target": who, "kind": "machine_condition_held", "key": f"machine:{key}",
                "alias": c["alias"], "stage": int(page.get("stage") or 0), "id": nid, "severity": "low",
                "text": f"Machine {c['alias']} reported {c['condition']} since {ends.shown(c['first'])} by "
                        f"{', '.join(c['seen_by'])}, but your own heal check {', '.join(checks)} sees it "
                        f"healthy: {why}. No recovery page "
                        f"was sent; nothing to do unless you see otherwise."}

    def condition(self, key: str, c: dict, targets: list[str], doc: dict, acts: list[dict]) -> None:
        now, page = self.now, c.setdefault("page", {})
        held = _vouched(c, targets, now, self.healthy)
        if held:
            # The owner's own check sees the machine healthy: no recovery page, one low note per episode.
            who, checks = held
            page["held"] = {"by": who, "checks": checks, "at": now}
            if (page.get("pending") or {}).get("kind") == "machine_condition":
                return   # a recovery page recorded before the hold stays unclaimed until it lifts
            self.held_note(key, c, page, who, checks)
            self.claim(page, targets)
            self.settle_task(c, targets)
            return
        page.pop("held", None)
        why, silent = self.quiet(c, now, doc)
        if why and (silent or "stage" in page):
            # Known, or nobody needs it: no further page, one daily-review record, the user's alert clears.
            page["quiet"] = why
            pend = page.get("pending")
            if pend and pend.get("kind") == "machine_condition" and (silent or int(pend.get("stage") or 0) > 0):
                page.pop("pending")
            doc.setdefault("quiet", {})[c["alias"]] = {
                "condition": c["condition"], "first": c["first"], "why": why, "at": now,
                "seen_by": list(c.get("seen_by") or [])}
            self.claim(page, targets)
            self.settle_task(c, targets)
            return
        if page.pop("quiet", None) is not None and "stage" in page:
            page.update(at=now)   # the steps resume from now, not from the page before the quiet spell
            page.pop("unable_since", None)
        target = _page_step(page, targets, now, self.able)
        coordinators = [w for w in c.get("seen_by") or [] if (c.get("escalate_by") or {}).get(w) == "coordinator"]
        if target == USER and coordinators:
            target = coordinators[0]   # its heal check escalates to its coordinator, not the user
        if target:
            # The text is fixed for this step (its duration too): a resend after a crash is the same note.
            _set_pending_page(page, target, "machine_condition", f"machine:{key}", c["alias"], float(c["first"]),
                              condition_text(c, page, targets, target, now))
        self.claim(page, targets)
        if why:
            self.settle_task(c, targets)   # quiet (paused, a known fault, no work needs it): its owner hears once, no task
            return
        _task_step(c, key, targets, page, now, self.able, self.budgets, acts, self.task_status)
        self.claim(c.get("task") or {}, targets)

    def changes(self, ledger: dict, doc: dict) -> tuple[bool, list[str]]:
        """Page each overdue change; (whether the ledger changed, the lines of the ones auto-closed)."""
        now = self.now
        changed, shut, hushed = False, [], {}
        for c in ledger.get("changes", []):
            late = overdue(c, now)
            if not late:
                continue
            rule = auto_close_rule(c, now)
            if rule:   # nothing to undo: closed here, under the lock, so once across daemons and restarts
                (c.get("page") or {}).pop("pending", None)
                c.update(closed=now, closed_why=f"auto-closed: {rule}", closed_by=f"{AUTO_CLOSE}: {rule}",
                         auto_closed={"at": now, "rule": rule, "sweeper": self.claimer})
                changed = True
                shut.append(f"machine change #{c['id']} on {c['alias']} auto-closed ({rule}): {c['what']}")
                continue
            if auto_undo_waits(c, now) and self.able(str(c.get("by") or ""))[0]:
                # its project's daemon runs the undo (Probes); paged only once that gave up
                if (c.get("page") or {}).pop("pending", None) is not None:
                    changed = True
                continue
            self.overdue_change(c, late, doc, hushed)
            changed = True
        return changed, shut

    def overdue_change(self, c: dict, late: str, doc: dict, hushed: dict) -> None:
        now, page = self.now, c.setdefault("page", {})
        if "stage" not in page and "first" not in page:
            # its project gone or paused: the machine's recovery owner (then its fallback) has it from the start
            # (kept when nobody else is in its chain: someone always has it)
            whom = chain(c["alias"], c.get("by"))
            page["skip"] = [t for t in whom[:1] if len(whom) > 1 and _ask_able(self.able, t)[1] in GONE_OR_PAUSED]
        page.setdefault("first", now)
        makers = [t for t in chain(c["alias"], c.get("by")) if t not in (page.get("skip") or [])]
        if c["alias"] not in hushed:
            hushed[c["alias"]] = change_quiet(c["alias"], now, doc)
        why = hushed[c["alias"]]
        if why and "stage" in page:
            # paused, held or out: its own project has its page, nobody past it until that ends
            page["quiet"] = why
            if int((page.get("pending") or {}).get("stage") or 0) > 0:
                page.pop("pending")
            self.claim(page, makers)
            return
        if page.pop("quiet", None) is not None and "stage" in page:
            page.update(at=now)   # the steps resume from now, not from the page before the pause
            page.pop("unable_since", None)
        if makers and "stage" in page and int(page["stage"]) >= len(makers):
            # paged to the user by an older release: back to its last project, re-paged now
            page.update(stage=len(makers) - 1, at=now - REPAGE_S)
            if (page.get("pending") or {}).get("target") == USER:
                page.pop("pending")
        # Never to the user while a project is in its chain: its coordinator decides (asking the user
        # itself only if it cannot); the user hears of it only when no project could ever take it.
        target = _page_step(page, makers, now, self.able, to_user=lambda: not makers)
        repeat = int(page.get("repeat") or 0)
        if target is None and makers and "stage" in page and int(page["stage"]) == len(makers) - 1 \
                and now - float(page["at"]) >= REPAGE_S:
            # still open a day on: its last project hears again, at most once a day
            repeat += 1
            page.update(at=now, repeat=repeat)
            target = makers[-1]
        if target:
            self.page_overdue(c, page, target, late, repeat)
        self.claim(page, makers)

    def page_overdue(self, c: dict, page: dict, target: str, late: str, repeat: int) -> None:
        now = self.now
        episode = float(c.get("page_from") or c["added"])
        line = expired_line(c, now, late, c.get("auto_undo_failed") or {})
        if target == USER:
            text = (f"An expired machine change has no project to decide it: {line} Renew, close or undo it, "
                    f"or name a recovery owner (`ttp machines set {c['alias']} --owner <project>`).")
        else:
            text = (f"Expired machine change ({late}"
                    + (f", still open after {repeat} daily reminder{'s' if repeat > 1 else ''}" if repeat else "")
                    + f"): {line} {CHANGE_CHOICES} Decide it yourself: the user needs to give no word for it; "
                    f"ask the user (ask_user) only if you cannot decide.")
        _set_pending_page(page, target, "machine_change_overdue", f"machine-change:{c['id']}", c["alias"], episode, text)
        suffix = f"/r{repeat}" if repeat else ""
        page["pending"]["id"] += suffix
        page["pending"].update(line=line, by=c.get("by"), change=c["id"])
        # Normal unless a live serving machine's change is past its end unconfirmed; one
        # fingerprint per change, episode and daily repeat, so each project hears of it once a day (alerts.py).
        m_entry = machines.load().get(c["alias"]) or {}
        severity = alerts.change_severity(c, now, alerts.serving_machine(m_entry))
        if repeat and now - float(page["first"]) >= USER_AFTER_S and change_risk(c, m_entry):
            severity = "high"   # a risky change its projects left a day: its coordinator hears it high
        page["pending"].update(
            severity=severity, fp=alerts.change_fingerprint(f"machine-change:{c['id']}", episode) + suffix)


def route(now: float | None = None, able: Callable[[str], tuple[bool, str]] | None = None,
          claimer: str = "", healthy: Callable[[str, str, float, str], list[str]] | None = None,
          quiet: Callable[[dict, float, dict], tuple[str, bool]] | None = None,
          budgets: dict | None = None, task_status: Callable[[str, str], str | None] | None = None,
          log: Callable[[str], None] | None = None, lists: Callable[[str], bool] | None = None) -> list[dict]:
    """The pages to deliver now, model-free: [{target, kind, key, alias, stage, id, text}]. Each due
    page is recorded as pending; the pending pages nobody holds (or whose claim lapsed after CLAIM_S)
    that `claimer` may deliver (may_claim; `lists(alias)`: its charter lists the machine) are claimed
    for it and returned. Mark each `delivered` once it went out, or `release` it.
    `quiet` (default quiet_reason) stops a condition's escalation, or every page of it. `budgets`
    (outagetask.budgets) times the outage task; `task_status` reads its state (outagetask.task_status).
    An overdue entry with nothing to undo is closed instead of paged (auto_close_rule), logged to `log`."""
    if healthy is None:
        from .responsibilities import healthy_checks as healthy
    pager = _Pager(time.time() if now is None else now, able or can_act, claimer, healthy, quiet or quiet_reason,
                   budgets or outagetask.budgets(None), task_status or outagetask.task_status,
                   log or (lambda m: None), lists)
    with _locked():
        doc = _read(ROUTES, {"conditions": {}})
        pager.conditions(doc, _read(LEDGER, {"next": 1, "changes": []}).get("changes", []))
        doc["quiet"] = {a: q for a, q in (doc.get("quiet") or {}).items()
                        if isinstance(q, dict) and pager.now - float(q.get("at") or 0) < QUIET_KEPT_S}
        _store_outages(doc, outage_entries(pager.now, doc))
        _write(ROUTES, doc)
        ledger = _read(LEDGER, {"next": 1, "changes": []})
        changed, shut = pager.changes(ledger, doc)
        if changed:
            _write(LEDGER, ledger)
    for line in shut:   # only once written
        pager.log(line)
    return pager.out


GONE_OR_PAUSED = ("not a project of this user", "it is paused")   # can_act's answers that pass a maker over at once
CHANGE_CHOICES = ("For each: renew it (`ttp machines change edit <id> --expires <time>`) if the change is still "
                  "needed; close it (`ttp machines change close <id>`) to keep the change, or when its undo is a "
                  "no-op; or undo it (run its undo, then close it).")


def expired_line(c: dict, now: float, late: str = "", gave_up: dict | None = None) -> str:
    """One expired change for its page: id, machine, author, age, what and why, its undo, and a gave-up auto-undo."""
    from . import outagemsg
    gave_up = gave_up or {}
    return (f"#{c['id']} on {c['alias']} by {c.get('by') or '?'}, made "
            f"{outagemsg.duration(now - float(c.get('since') or c.get('added') or now))} ago"
            + (f", {late}" if late else "") + f": {c['what']}. Undo: `{c['undo']}`."
            + (f" Its auto-undo gave up ({gave_up.get('why')})"
               + (f"; its output ended: {_ellipsize(str(gave_up['tail'])[-AUTO_UNDO_PAGE_TAIL_CHARS:], AUTO_UNDO_PAGE_TAIL_CHARS)}"
                  if gave_up.get("tail") else "") + "." if gave_up else ""))


def batches(pages: list[dict]) -> list[list[dict]]:
    """route's pages, grouped for delivery: one project's expired-change pages go out as one item (batch_text);
    every other page, and a change page to the user, alone. Order kept by each group's first page."""
    out: list[list[dict]] = []
    by: dict[str, list[dict]] = {}
    for pg in pages:
        if pg.get("kind") == "machine_change_overdue" and pg.get("target") != USER and pg.get("line"):
            if pg["target"] not in by:
                by[pg["target"]] = []
                out.append(by[pg["target"]])
            by[pg["target"]].append(pg)
        else:
            out.append([pg])
    return out


def batch_text(pages: list[dict]) -> str:
    """The one item a project gets for its expired-change pages: each record on a line, then the choices."""
    if len(pages) == 1 or not all(pg.get("line") for pg in pages):
        return pages[0]["text"]
    lines = "\n".join(f"- {pg['line']}" for pg in pages)
    return (f"{len(pages)} machine changes are past their end:\n{lines}\n{CHANGE_CHOICES} Decide each yourself: "
            f"the user needs to give no word for them.")


def orphan_lines(now: float | None = None, where=None) -> list[str]:
    """`ttp status`: each pending user page no project on this host may deliver (route's orphans), one line each."""
    now = time.time() if now is None else now
    out = []
    for name, empty in ((ROUTES, {"conditions": {}}), (LEDGER, {"next": 1, "changes": []})):
        doc = _read(name, empty)
        items = doc.get("conditions", {}).values() if name == ROUTES else doc.get("changes", [])
        for c in items:
            for slot in (c.get("page"), c.get("task")) if isinstance(c, dict) else ():
                pend = slot.get("pending") if isinstance(slot, dict) else None
                if pend and pend.get("orphan") and now - float(pend.get("claimed") or 0) >= CLAIM_S:
                    out.append(f"undelivered machine page (no project here may deliver it, since "
                               f"{ends.shown(float(pend['orphan']), where)}): {_ellipsize(pend.get('text'), TEXT_CHARS)}")
    return out


def acting_now(c: dict) -> str:
    """Who is acting on condition `c` now, from its page state (outagemsg wording)."""
    from . import outagemsg
    page = c.get("page") or {}
    targets = chain(c["alias"])
    if not targets:
        return "nobody: no recovery owner set"
    if page.get("held"):
        return f"nobody: {page['held'].get('by')}'s heal check sees it healthy"
    if page.get("quiet"):
        return f"nobody: not escalated ({page['quiet']})"
    if "stage" not in page:
        return f"nobody yet: {targets[0]} is paged once its grace ends"
    stage = int(page["stage"])
    if stage >= len(targets):
        return outagemsg.TO_USER
    m = machines.load().get(c["alias"]) or {}
    who = targets[stage]
    return outagemsg.actor(who, "owner" if who == m.get("recovery_owner") else
                           "fallback" if who == m.get("recovery_fallback") else "",
                           # `why` outlives a step (the next page names it); `unable_since` is this target's
                           f"cannot act yet: {page['why']}" if page.get("why") and page.get("unable_since") else "")


def condition_line(c: dict, now: float, where=None, so_far: bool = True) -> str:
    """'down since <start> (<duration> so far; seen by ...): <text>. Acting now: <who>[. Tracked task: #N]'.
    `so_far` False leaves out the duration (the coordinator digest, which would else reword it each turn)."""
    from . import outagemsg
    page = c.get("page") or {}
    lasted = f"{outagemsg.duration(now - float(c['first']))} so far; " if so_far else ""
    task = tracked(c)[0]
    tid = outagemsg._int(task)
    name = f"#{tid}" if tid else task if isinstance(task, str) else ""
    return (f"{c['condition']} since {ends.shown(c['first'], where)} ({lasted}seen by "
            f"{', '.join(c.get('seen_by') or [])}): {c.get('text') or 'no detail'}. "
            f"{outagemsg.ACTING} {acting_now(c)}" + (f". Tracked task: {name}" if name else ""))


def tracked(c: dict) -> tuple[Any, Any]:
    """(task, due) a condition's messages name: its outage task (outagetask.py) as '<label> in <project>',
    else a task id and due time a page or the condition records."""
    t, page = c.get("task"), c.get("page") or {}
    if isinstance(t, dict):
        return f"{t.get('label')} in {t.get('project')}", t.get("due")
    return page.get("task") or t, page.get("due") or c.get("due")


def condition_text(c: dict, page: dict, targets: list[str], target: str, now: float) -> str:
    """A machine_condition page's text for this step (outagemsg.facts): since when and how long, who is
    acting now (the target, its role, and who was passed over and why), the tracked task and due time
    when the page or condition records one, the pages already sent, and the next step."""
    from . import outagemsg
    stage = int(page.get("stage") or 0)
    m = machines.load().get(c["alias"]) or {}
    passed = f"{targets[stage - 1]} cannot act: {page.get('why') or 'no answer'}" if 0 < stage <= len(targets) else ""
    if target == USER:
        acting = outagemsg.actor(None, passed=passed)
        step = (f"the user checks and recovers {c['alias']}, or names a project that can "
                f"(`ttp machines set {c['alias']} --owner <project>`)")
    else:
        role = ("owner" if target == m.get("recovery_owner") else "fallback" if target == m.get("recovery_fallback")
                else "coordinator of the reporting project" if target in (c.get("seen_by") or []) else "")
        acting = outagemsg.actor(target, role, passed)
        step = f"{target} checks and recovers it; record any live change with `ttp machines change add`"
    tried = [f"recovery page {i + 1} to {t}" for i, t in enumerate(targets[:stage])]
    task, due = tracked(c)
    return (f"Machine {c['alias']} {c['condition']}, seen by {', '.join(c.get('seen_by') or [])}: "
            f"{c.get('text') or 'no detail'}. Recovery page {stage + 1}. "
            + outagemsg.facts(float(c["first"]), now, acting, task=task, due=due, tried=tried,
                              next_step=step))


def _settle_page(sent: dict, done: bool) -> bool:
    """Mark the pending page `sent` delivered (done) or free to retry; False when it is no longer pending."""
    with _locked():
        for name, empty in ((ROUTES, {"conditions": {}}), (LEDGER, {"next": 1, "changes": []})):
            doc = _read(name, empty)
            items = doc.get("conditions", {}).values() if name == ROUTES else doc.get("changes", [])
            slots = [c.get(s) for c in items if isinstance(c, dict) for s in ("page", "task")]
            for slot in slots:
                pend = slot.get("pending") if isinstance(slot, dict) else None
                if not pend or pend.get("id") != sent.get("id"):
                    continue
                if done:
                    slot.pop("pending")
                    slot["delivered"] = sent["id"]
                else:
                    pend.pop("claimed", None)
                    pend.pop("claimed_by", None)
                _write(name, doc)
                return True
    return False


def delivered(page: dict) -> bool:
    """Page `page` (from `route`) went out: it is not sent again."""
    return _settle_page(page, True)


def release(page: dict) -> bool:
    """Page `page` (from `route`) could not go out: the next tick retries it."""
    return _settle_page(page, False)


def condition_open(key: str, now: float | None = None) -> bool:
    """Whether condition `key` (alias:condition) is still reported (alerts.holds)."""
    return condition_live(conditions().get(key), now)


def condition_live(c: Any, now: float | None = None) -> bool:
    """Whether loaded condition `c` (a conditions() value) is still reported (condition_open)."""
    now = time.time() if now is None else now
    return isinstance(c, dict) and now - float(c.get("last") or 0) < CONDITION_GONE_S \
        and not (c.get("page") or {}).get("quiet")


def change_overdue(cid: int, now: float | None = None) -> bool:
    """Whether change #cid is open and overdue (alerts.holds)."""
    return any(c.get("id") == cid and overdue(c, now) for c in changes())


# probes -------------------------------------------------------------------------------------------

PROBE_BROKEN_KIND = "change_probe_broken"   # the event a broken until-probe queues for the coordinator
TRIVIAL_CODE = "always exits 0"   # how a stored until-probe that always exits 0 is reported broken


class Probes:
    """Runs the until-probes of the entries project `p` made, in the background, from its root."""

    def __init__(self, p, log: Callable[[str], None] = print):
        self.p, self.log = p, log
        self._procs: dict[int, tuple[subprocess.Popen, float, str]] = {}
        self._probed: dict[int, float] = {}
        self._errs: dict[int, Any] = {}   # id(proc) -> its stderr file
        self._reported: dict[int, str] = {}   # change id -> the broken kind ("exit 2", "timeout") already reported
        self._passes: dict[int, tuple[str, float, int]] = {}   # change id -> (probe, set at, its passes in a row)
        self._undos: dict[int, tuple[subprocess.Popen, float, Any, dict]] = {}   # id -> (proc, started, output, claim)
        self._undo_waits: dict[int, str] = {}   # id -> why its auto-undo waits (a pause, an outage), logged once
        self._oprocs: dict[int, tuple[subprocess.Popen, float, str]] = {}   # order-end probes, as _procs
        self._oprobed: dict[int, float] = {}
        self._xprocs: dict[str, tuple[subprocess.Popen, float, str]] = {}   # end-when probes, by alias
        self._xprobed: dict[str, float] = {}

    def tick(self, now: float | None = None) -> None:
        now = time.time() if now is None else now
        try:
            if getattr(self.p, "state", None):
                apply_requests(self.p.state, self.log)
        except OSError as e:   # kept queued for the next tick
            self.log(f"queued machine-ledger requests not applied yet: {e}")
        passed, unpassed = {}, set()
        started = {cid: v[1] for cid, v in self._procs.items()}
        since = {c.get("id"): float(c.get("page_from") or c.get("added") or 0) for c in changes()}
        for cid, (rc, probe, err) in ends.reap_probes(self._procs, self._errs, now, self.p).items():
            if started.get(cid, now) < since.get(cid, 0):   # began before its probe was (re)set: says nothing of it
                self._passes.pop(cid, None)
                continue
            if rc == 0 or (rc not in ends.NOT_YET_RCS and detach.failed_check(probe, rc)):   # the jobs it waits on ended, even if one failed
                self._reported.pop(cid, None)
                was = self._passes.get(cid, ("", 0.0, 0))
                n = was[2] + 1 if was[:2] == (probe, since.get(cid, 0)) else 1
                self._passes[cid] = (probe, since.get(cid, 0), n)
                if n <= PROBE_PASSES:   # not every round while the entry stays open overdue
                    self.log(f"machine change #{cid}: its until-probe passed ({n} of {PROBE_PASSES} in a row; "
                             f"exit {rc}): {(err or 'no output')[-300:]}")
                if n >= PROBE_PASSES:
                    passed[(cid, probe)] = (rc, err)
                continue
            self._passes.pop(cid, None)
            if rc in ends.NOT_YET_RCS:   # 255 only once ssh cannot reach the host it names: says nothing either way
                self._reported.pop(cid, None)
                if rc != netwait.UNREACHABLE_RC:
                    unpassed.add((cid, probe))
            else:   # broken, a timeout too (as ends.EndProbes reads it): said once per kind, not every round
                self._broken(cid, probe, rc, err, now)
        if passed or any((c.get("id"), c.get("probe")) in unpassed and c.get("probe_passed") for c in changes()):
            self._mark(passed, unpassed, now)
        self._tasks(now)
        self._order_ends(now)
        self._outages(now)
        self._renew(now)
        self._auto_undos(now)
        for c in changes():
            if c.get("kind") == POWER_CYCLE and float(c.get("expires") or 0) <= now:   # any daemon: the maker's may be gone
                with contextlib.suppress(ValueError):   # another daemon closed it first
                    close_change(int(c["id"]), "the planned power cycle is past", self.p.name, now)
        open_ids = set()
        for c in changes():
            cid = c.get("id")
            open_ids.add(cid)
            if c.get("by") != self.p.name or not c.get("probe") or cid in self._procs \
                    or now - float(c.get("page_from") or c.get("added") or 0) < PROBE_GRACE_S \
                    or now - self._probed.get(cid, 0) < ends.PROBE_EVERY_S:
                continue
            self._probed[cid] = now
            if trivial_probe(c):   # stored before add and edit refused it: never run, so it never ends the entry
                self._broken(cid, c["probe"], TRIVIAL_CODE, "it is or ends in `true`, `:` or `exit 0`, so its pass "
                             "would say nothing; end the test with `|| exit 1` instead", now)
                continue
            try:
                self._procs[cid] = (ends.spawn_probe(self.p, c["probe"], self._errs, stdout=True), now, c["probe"])
            except OSError as e:
                self.log(f"machine change #{cid}: until-probe could not start: {e}")
        for cid in set(self._passes) - open_ids:   # closed: its streak is over
            del self._passes[cid]

    def _mark(self, passed: dict, unpassed: set, now: float) -> None:
        """Record the until-probes that passed PROBE_PASSES times in a row ({(id, probe): (rc, output tail)}),
        and clear the pass and its pages of those that said "not yet" since (`unpassed`): a pass an edit's
        probe replaced is not the entry's."""
        with _locked():
            doc = _read(LEDGER, {"next": 1, "changes": []})
            for c in doc.get("changes", []):
                key = (c.get("id"), c.get("probe"))
                if c.get("closed"):
                    continue
                if key in passed and not c.get("probe_passed"):
                    rc, out = passed[key]
                    c.update(probe_passed=now, probe_out=out[-300:])
                    if rc:
                        c["probe_job_failed"] = detach.failed_why(c["probe"], rc, self.p.root)
                elif key in unpassed and c.get("probe_passed"):
                    self.log(f"machine change #{c['id']}: its until-probe passed before but says not yet now: "
                             f"no longer overdue")
                    for k in ("probe_passed", "probe_job_failed", "probe_out", "auto_undo_next", "auto_undo_tries"):
                        c.pop(k, None)   # a later pass starts a fresh auto-undo episode too
                    if c.pop("page", None) is not None:
                        c["page_from"] = now   # a later pass starts a new page episode
            _write(LEDGER, doc)

    def _tasks(self, now: float) -> None:
        """Mark this project's open entries whose until-task is over (task_ended), so any daemon's route
        pages it as overdue."""
        over = {(c["id"], c["until_task"]): why for c in changes() if c.get("by") == self.p.name
                and c.get("until_task") and not c.get("task_ended") and (why := task_over(self.p, c["until_task"]))}
        if not over:
            return
        status = {}   # the task's end when it resolved to one (auto_close_rule); none when deleted or unknown
        for _, tid in over:
            row = self.p.db.task(int(tid)) if str(tid).isdigit() else None
            if row is not None and row["status"] in TERMINAL_TASK_STATES:
                status[tid] = row["status"]
        with _locked():
            doc = _read(LEDGER, {"next": 1, "changes": []})
            for c in doc.get("changes", []):   # not an until-task an edit replaced meanwhile
                if (c.get("id"), c.get("until_task")) in over and not c.get("closed") and not c.get("task_ended"):
                    c.update(task_ended=now, task_end_why=over[(c["id"], c["until_task"])],
                             **({"task_status": status[c["until_task"]]} if c["until_task"] in status else {}))
            _write(LEDGER, doc)

    def _order_ends(self, now: float) -> None:
        """Stamp order_ended_at (with order_end_evidence) on this project's user-ordered entries, closed ones too,
        whose order end passed: its time, or its probe exiting 0, run here as until-probes are and never in the
        guard hook."""
        done = {}
        for cid, (rc, probe, out) in ends.reap_probes(self._oprocs, self._errs, now, self.p).items():
            if rc == 0:
                done[(cid, probe)] = f"its probe exited 0: {(out or 'no output')[-200:]}"
            elif rc not in ends.NOT_YET_RCS:
                self.log(f"machine change #{cid}: its order-end probe exits {rc}: {(out or 'no output')[-200:]}")
        for c in changes(open_only=False):
            oe, cid = c.get("order_end") or {}, c.get("id")
            if c.get("by") != self.p.name or not oe or c.get("order_ended_at"):
                continue
            if oe.get("at") and now >= float(oe["at"]):
                done[(cid, oe["at"])] = f"its time {ends.shown(float(oe['at']), self.p)} passed"
            elif oe.get("probe") and cid not in self._oprocs and now - self._oprobed.get(cid, 0) >= ends.PROBE_EVERY_S:
                self._oprobed[cid] = now
                try:
                    self._oprocs[cid] = (ends.spawn_probe(self.p, oe["probe"], self._errs, stdout=True), now, oe["probe"])
                except OSError as e:
                    self.log(f"machine change #{cid}: order-end probe could not start: {e}")
        if not done:
            return
        with _locked():
            doc = _read(LEDGER, {"next": 1, "changes": []})
            for c in doc.get("changes", []):   # not an order end an edit replaced meanwhile
                oe = c.get("order_end") or {}
                why = done.get((c.get("id"), oe.get("probe") or oe.get("at")))
                if why and not c.get("order_ended_at"):
                    c.update(order_ended_at=now, order_end_evidence=why + (f" (ended by message #{oe['msg']})"
                                                                                  if oe.get("msg") else ""))
                    self.log(f"machine change #{c['id']}: the user's order ended ({why}); its undo may run")
            _write(LEDGER, doc)

    def _outages(self, now: float) -> None:
        """This project's known outages with an end-when probe: run it every PROBE_EVERY_S. Exit 0 ends the
        entry. Still failing within two probe rounds of the end, it extends by OUTAGE_STEP_S, never past
        OUTAGE_MAX_S since it began, and notes the renewal for the daily review (OUTAGE_RENEWED): a route
        still down does not page again by the clock alone."""
        mine = {a: e[self.p.name] for a, e in outage_entries(now).items() if self.p.name in e}
        for alias, (rc, probe, out) in ends.reap_probes(self._xprocs, self._errs, now, self.p).items():
            rec = mine.get(alias)
            if not rec or rec.get("probe") != probe:   # edited or ended meanwhile: says nothing of it
                continue
            if rc == 0:
                _clear_outage(alias, self.p.name, now)
                self.log(f"known outage on {alias}: its end-when probe passed; ended")
            elif rc in ends.NOT_YET_RCS and float(rec["until"]) - now <= 2 * ends.PROBE_EVERY_S:
                end = min(float(rec["until"]) + OUTAGE_STEP_S, float(rec.get("since") or now) + OUTAGE_MAX_S)
                if end > float(rec["until"]):
                    with _locked():
                        doc = _read(ROUTES, {"conditions": {}})
                        got = outage_entries(now, doc)
                        cur = (got.get(alias) or {}).get(self.p.name)
                        if cur and cur.get("probe") == probe:
                            cur["until"] = end
                            _store_outages(doc, got)
                            n = int((doc.get(OUTAGE_RENEWED, {}).get(alias) or {}).get("count") or 0) + 1
                            doc.setdefault(OUTAGE_RENEWED, {})[alias] = {"by": self.p.name, "count": n, "at": now,
                                                                         "until": end}
                            _write(ROUTES, doc)
                    self.log(f"known outage on {alias}: its end-when probe still fails; extended to "
                             f"{ends.shown(end, self.p)}")
            elif rc not in ends.NOT_YET_RCS:
                self.log(f"known outage on {alias}: its end-when probe exits {rc}: {(out or 'no output')[-200:]}")
        for alias, rec in mine.items():
            if rec.get("probe") and alias not in self._xprocs and now - self._xprobed.get(alias, 0) >= ends.PROBE_EVERY_S:
                self._xprobed[alias] = now
                try:
                    self._xprocs[alias] = (ends.spawn_probe(self.p, rec["probe"], self._errs, stdout=True), now, rec["probe"])
                except OSError as e:
                    self.log(f"known outage on {alias}: end-when probe could not start: {e}")

    def _renew(self, now: float) -> None:
        """Routine default (routinedefault.py): renew this project's open entries about to expire (within
        renew_lead: a tenth of the span), or expired, whose own task is still open or whose until-probe still
        says not yet, by the entry's own span (renew_span). One whose until-task is open or whose until-probe
        fails renews as long as that holds; one kept open only by the task that made it, at most RENEW_MAX
        times. Its end (the task ended, the probe passed) stops the renewals and goes the usual way: a no-op
        undo or --auto-undo closes it, anything else pages. Never runs an undo itself."""
        from . import routinedefault as rd
        try:
            cfg = self.p.config() if callable(getattr(self.p, "config", None)) else {}
        except Exception:   # an unreadable config: the default stays on, as documented
            cfg = {}
        if not rd.on(cfg):
            return
        due = {}
        for c in changes():
            if c.get("by") != self.p.name or c.get("closed") or c.get("kind") == POWER_CYCLE \
                    or c.get("kind") in EXPIRY_UNDO_KINDS or c.get("auto_undo") or noop_undo(c.get("undo")) \
                    or c.get("probe_passed") or c.get("probe_job_failed") or c.get("task_ended") \
                    or not c.get("expires") or float(c["expires"]) - now > renew_lead(c):
                continue
            why, held = "", False   # held: its own end (until-task, until-probe) keeps it needed, no cap
            for tid, own_end in ((c.get("until_task"), True), (c.get("task"), False)):
                row = self.p.db.task(int(tid)) if str(tid or "").isdigit() else None
                if row is not None and row["status"] not in TERMINAL_TASK_STATES:
                    why, held = f"its {'until-' if own_end else ''}task #{tid} is still {row['status']}", own_end
                    break
            if not held and c.get("probe") and not trivial_probe(c) and c.get("id") not in self._reported:
                why, held = "its until-probe still says not yet", True
            if why and (held or int(c.get("renewals") or len(c.get("auto_renewed") or [])) < rd.RENEW_MAX):
                due[c["id"]] = (why, held)
        if not due:
            return
        done = []
        with _locked():
            doc = _read(LEDGER, {"next": 1, "changes": []})
            for c in doc.get("changes", []):
                if c.get("id") not in due or c.get("closed") or c.get("by") != self.p.name:
                    continue
                old = float(c["expires"])
                c["renew_span"] = _original_span(c)   # kept: each renewal is the original span, never the grown one
                span = renew_span(c)
                c["expires"] = max(old, now) + span
                c["renewals"] = int(c.get("renewals") or len(c.get("auto_renewed") or [])) + 1
                c["auto_renewed"] = [*(c.get("auto_renewed") or []),
                                     {"at": now, "from": old, "why": due[c["id"]][0]}][-RENEW_KEPT:]
                if c.pop("page", None) is not None:
                    c["page_from"] = now   # a later expiry starts a new page episode
                done.append(c)
            _write(LEDGER, doc)
        for c in done:
            n, (why, held) = c["renewals"], due[c["id"]]
            msg = (f"renewed #{c['id']} on {c['alias']} to {ends.shown(c['expires'], self.p)} "
                   f"({f'renewal {n}, until its end' if held else f'{n} of {rd.RENEW_MAX}'}): {why}: {c['what']}")
            self.log(f"machine change {msg}")
            with contextlib.suppress(Exception):   # the renewal stands even if its record cannot be written
                rd.record(self.p.db, "renew", f"machine-change:{c['id']}", msg,
                          f"ttp machines change edit {c['id']} --expires <time>, or close it", now)

    def _auto_undos(self, now: float) -> None:
        """Run the undo of this project's --auto-undo entries once due (module doc: Auto-undo): reap the runs
        that ended or ran past AUTO_UNDO_TIMEOUT_S (their whole group killed), settle a claim no run of this
        daemon holds (a restart interrupted it) without running it again, then claim and start the due ones
        whose machine is not paused or out."""
        for cid, (proc, started, out, claim) in list(self._undos.items()):
            rc = proc.poll()
            if rc is None and now - started < AUTO_UNDO_TIMEOUT_S:
                continue
            del self._undos[cid]
            if rc is None:
                _kill_group(proc)
            self._settle_undo(cid, claim, "timeout" if rc is None else rc, _undo_output_tail(out), now)
        for c in changes():
            claim = c.get("auto_undo_claim")
            if c.get("by") == self.p.name and isinstance(claim, dict) and c.get("id") not in self._undos:
                self._settle_undo(int(c["id"]), claim, "interrupted", "", now)
        from . import ruleguard
        for c in changes():
            cid = c.get("id")
            if c.get("by") != self.p.name or cid in self._undos or not auto_undo_due(c, now):
                continue
            if why := ruleguard.undo_refusal(str(c.get("undo") or "")):
                self._hold_undo(int(cid), why, now)
                continue
            why = auto_undo_paused(c, self.p, now)
            if why:   # waits, unpaged, until the pause or outage ends
                if self._undo_waits.get(cid) != why:
                    self._undo_waits[cid] = why
                    self.log(f"machine change #{cid}: its auto-undo waits: {why}")
                continue
            self._undo_waits.pop(cid, None)
            claim = self._claim_undo(int(cid), now)
            if not claim:
                continue
            out = tempfile.TemporaryFile()
            try:   # its own session and process group, never the daemon's; no stdin
                proc = subprocess.Popen(claim["undo"], shell=True, cwd=str(self.p.root),
                                        env=project.command_env(self.p), stdin=subprocess.DEVNULL, stdout=out,
                                        stderr=subprocess.STDOUT, start_new_session=True)
            except OSError as e:
                out.close()
                self._settle_undo(int(cid), claim, "could not start", str(e), now)
                continue
            self._undos[int(cid)] = (proc, now, out, claim)
            self.log(f"machine change #{cid}: auto-undo try {claim['try']} of {AUTO_UNDO_TRIES} started "
                     f"(pid {proc.pid}): {claim['undo'][:200]}")

    def _hold_undo(self, cid: int, why: str, now: float) -> None:
        """Hold entry `cid`'s auto-undo, never run: it runs a user-ordered change's undo (ruleguard.undo_refusal).
        It is recorded as given up, so route pages it with the reason and no run follows."""
        with _locked():
            doc = _read(LEDGER, {"next": 1, "changes": []})
            c = next((c for c in doc.get("changes", []) if isinstance(c, dict) and c.get("id") == cid), None)
            if c is None or c.get("auto_undo_claim") or c.get("auto_undo_failed"):
                return
            c["auto_undo_failed"] = {"at": now, "why": f"held, not run: {why}", "tail": ""}
            _write(LEDGER, doc)
        self.log(f"machine change #{cid}: auto-undo held, not run: {why[:300]}")

    def _claim_undo(self, cid: int, now: float) -> dict | None:
        """Record the run before it starts, under the lock, so a restart never runs it twice: the claim, or
        None when the entry is no longer due or another run holds it."""
        with _locked():
            doc = _read(LEDGER, {"next": 1, "changes": []})
            c = next((c for c in doc.get("changes", []) if isinstance(c, dict) and c.get("id") == cid), None)
            if c is None or c.get("auto_undo_claim") or not auto_undo_due(c, now):
                return None
            n = int(c.get("auto_undo_tries") or 0) + 1
            claim = {"at": now, "by": self.p.name, "daemon_pid": os.getpid(), "try": n, "undo": c["undo"],
                     "token": os.urandom(6).hex()}
            c.update(auto_undo_claim=claim, auto_undo_tries=n)
            c.pop("auto_undo_next", None)
            _write(LEDGER, doc)
        return claim

    def _settle_undo(self, cid: int, claim: dict, rc, tail: str, now: float) -> None:
        """Record one run's outcome in the entry's history (auto_undo_runs) and act on it: exit 0 closes the
        entry; 1, 75 or 255 retries after PROBE_GRACE_S up to AUTO_UNDO_TRIES runs; anything else (a timeout,
        a failed start, a run a restart interrupted) gives up, which route pages with the tail."""
        tail = str(tail or "")[-AUTO_UNDO_TAIL_CHARS:]
        n = int(claim.get("try") or 1)
        retry = rc in AUTO_UNDO_RETRY_RCS and n < AUTO_UNDO_TRIES
        code = rc if isinstance(rc, str) else f"exit {rc}"
        if rc == 0:
            outcome = "ok"
        elif retry:
            outcome = f"{code}; retry after {PROBE_GRACE_S}s"
        elif rc in AUTO_UNDO_RETRY_RCS:
            outcome = f"gave up: {code} on each of {AUTO_UNDO_TRIES} tries"
        elif rc == "timeout":
            outcome = f"gave up: timed out after {AUTO_UNDO_TIMEOUT_S}s (its process group killed)"
        elif rc == "interrupted":
            outcome = (f"gave up: a daemon restart interrupted its run, so it is not run again (claim: try {n}, "
                       f"{ends.shown(float(claim.get('at') or now), self.p)} by {claim.get('by')}, daemon pid "
                       f"{claim.get('daemon_pid')})")
        else:
            outcome = f"gave up: {code}"
        with _locked():
            doc = _read(LEDGER, {"next": 1, "changes": []})
            c = next((c for c in doc.get("changes", []) if isinstance(c, dict) and c.get("id") == cid), None)
            if c is None or (c.get("auto_undo_claim") or {}).get("token") != claim.get("token"):
                return   # settled already, or the entry is gone
            c.pop("auto_undo_claim", None)
            run = {"at": claim.get("at"), "ended": now, "try": n, "rc": rc, "outcome": outcome, "tail": tail}
            c["auto_undo_runs"] = (list(c.get("auto_undo_runs") or []) + [run])[-AUTO_UNDO_RUNS_KEPT:]
            if rc == 0:
                (c.get("page") or {}).pop("pending", None)
                if not c.get("closed"):   # one closed by hand during the run keeps who closed it
                    c.update(closed=now, closed_why="auto-undo ok", closed_by=AUTO_UNDO)
                c["auto_undone"] = {"at": now, "try": n}
            elif retry:
                c["auto_undo_next"] = now + PROBE_GRACE_S
            else:
                c["auto_undo_failed"] = {"at": now, "why": outcome.removeprefix("gave up: "), "tail": tail}
            _write(LEDGER, doc)
        self.log(f"machine change #{cid}: auto-undo try {n}: {outcome}" + (f": {tail[-300:]}" if tail else ""))

    def _broken(self, cid: int, probe: str, rc, err: str, now: float) -> None:
        """Log a broken until-probe and queue one low event for the coordinator, keyed on the change, the
        probe and how it broke (its exit code or "timeout"), never its stderr: once across restarts too."""
        code = rc if isinstance(rc, str) else f"exit {rc}"
        if self._reported.get(cid) == code:
            return
        self._reported[cid] = code
        why = f"{code}: {err}" if err else code
        self.log(f"machine change #{cid}: its until-probe is broken ({why[-500:]})")
        fp = f"{PROBE_BROKEN_KIND}:{cid}:{hashlib.sha256(probe.encode()).hexdigest()[:12]}:{code}"
        db = self.p.db
        if db.one("SELECT id FROM events WHERE fingerprint=?", (fp,)):
            return
        c = next((x for x in changes() if x.get("id") == cid), {})
        db.x("INSERT INTO events(ts,source,kind,fingerprint,severity,text,status,task) VALUES(?,?,?,?,?,?,?,?)",
             (now, "daemon", PROBE_BROKEN_KIND, fp, "low",
              f"Machine change #{cid} on {c.get('alias', '?')} ({str(c.get('what', ''))[:200]}) ends when its "
              f"until-probe passes, but the probe is broken ({why[-300:]}; only 0 = over and 1, 75 or 255 = not "
              f"yet are valid, and it must finish within {ends.PROBE_TIMEOUT_S}s): {probe[:300]}. Unfixed, it is "
              f"flagged only once overdue ({ends.shown(float(c.get('expires') or now), self.p)}). Fix it: `ttp machines change edit {cid} --until-probe <command>`, or close "
              f"the change once it is undone.", "queued", c.get("task")))

    def stop(self) -> None:
        ends.stop_probes(self._procs, self._errs)
        ends.stop_probes(self._oprocs, self._errs)
        ends.stop_probes(self._xprocs, self._errs)
        for cid, (proc, _, out, claim) in list(self._undos.items()):   # nothing runs unobserved: paged as interrupted
            del self._undos[cid]
            _kill_group(proc)
            with contextlib.suppress(Exception):
                self._settle_undo(cid, claim, "interrupted", _undo_output_tail(out), time.time())


def _kill_group(proc: subprocess.Popen) -> None:
    """End an auto-undo and whatever it started: its own process group, never the daemon's."""
    try:
        pgid = os.getpgid(proc.pid)
        if pgid != os.getpgrp():
            os.killpg(pgid, signal.SIGKILL)
    except OSError:
        pass
    with contextlib.suppress(subprocess.SubprocessError, OSError):
        proc.wait(timeout=5)


def _undo_output_tail(out: Any) -> str:
    """The last AUTO_UNDO_TAIL_CHARS of a run's output file, which is then closed."""
    try:
        out.seek(0, os.SEEK_END)
        out.seek(max(0, out.tell() - 4 * AUTO_UNDO_TAIL_CHARS))
        return out.read().decode("utf-8", "replace")[-AUTO_UNDO_TAIL_CHARS:]
    except (OSError, ValueError):
        return ""
    finally:
        with contextlib.suppress(OSError):
            out.close()


# digest -------------------------------------------------------------------------------------------

# A clause that refuses a machine ("No authorization for <alias>", "never <alias>", "<alias> is
# excluded") does not make it the project's. A negation excludes an alias only where it governs it: it
# comes before the alias with only a list of aliases between its phrase and the alias, or the alias is
# the subject of a prohibition. One that limits how a machine is used ("box-a, never directly", "no more
# than 2 at a time on box-a", "use box-a without sudo", "box-a: do not modify") keeps it.
NEGATION_RE = re.compile(r"\b(?:no|not|never|none|nor|without|excluded?|exclusions?|prohibited|forbidden|"
                         r"off[- ]limits|disallowed|unauthori[sz]ed)\b|n't\b", re.I)
LIMIT_RE = re.compile(r"\b(?:no|not)\s+(?:more|less|fewer|longer|later|earlier|sooner|greater|higher|lower|"
                      r"over)\s+than\b|\bnot\s+only\b|\bno\s+matter\b", re.I)
PROHIBITED_RE = re.compile(r"\s*(?:[:\u2013\u2014-]|\b(?:is|are|stays?|remains?)\b)?\s*(?:strictly\s+|also\s+)?"
                           r"(?:excluded|prohibited|forbidden|off[- ]limits|disallowed|unauthori[sz]ed|out of scope|"
                           r"not\s+(?:allowed|authori[sz]ed|permitted|ours|in scope|to be used))\b", re.I)
# A negation followed only by a maintenance verb ("Do not reboot box-a") limits an action; it does not
# refuse the machine. Access verbs (use, run on, access, touch, take) still do.
MAINT_RE = re.compile(r"^\s*(?:(?:allowed|permitted|authori[sz]ed)\s+)?(?:to\s+)?(?:(?:(?:re)?boot|reset|restart|"
                      r"modify|upgrade|power[- ]cycle)\b\s*(?:,|\band\b|\bor\b)?\s*)+$", re.I)
GLUE_RE = re.compile(r"^\s*(?:(?:and|or|nor|the|a)\b\s*)*$", re.I)
CLAUSE_RE = re.compile(r"[.;!?](?=\s|$)|\n|\(|\)")


def _alias_refused(clause: str, start: int, end: int, alias_re) -> bool:
    """Whether the alias at clause[start:end] is the one a negation in the clause refuses."""
    after = alias_re.sub(" ", clause[end:])
    if PROHIBITED_RE.match(re.sub(r"^(?:\s*(?:,|\band\b|\bor\b)\s*)+", "", after)):
        return True
    before = LIMIT_RE.sub(lambda m: "_" * len(m.group()), clause[:start])
    neg = None
    for neg in NEGATION_RE.finditer(before):
        pass
    if not neg:
        return False
    between = before[neg.end():]
    if neg.group().lower() == "without":
        return bool(GLUE_RE.match(alias_re.sub(" ", between)))
    if MAINT_RE.match(between):
        return False
    # The negation's own phrase ends at a comma, colon or dash; past it, only a list of aliases continues it.
    *rest, own = re.split(r"[,:\u2013\u2014]|\s-\s", between)
    return not rest or all(GLUE_RE.match(alias_re.sub(" ", seg)) for seg in rest[1:] + [own])


# "Out of service" is left out: it is usually temporary ("until Monday", "for maintenance").
RETIRED_WORDS = r"(?:retired|decommissioned|do(?:n't| not)\s+use)\b"
# "box-a is retired", "box-a (decommissioned)", "box-a: do not use": the words right after the alias.
RETIRED_AFTER_RE = re.compile(r"\s*\(?\s*(?:(?:[:\u2013\u2014-]|\b(?:is|are|was|were|has been|have been|now|stays?|"
                              rf"remains?)\b)\s*)*{RETIRED_WORDS}", re.I)
# "box-a and box-b are retired": the words after a list of aliases, which a plural verb makes all of them.
RETIRED_LIST_RE = re.compile(rf"\s*(?:are|were|have been|remain|stay)\s+(?:now\s+)?{RETIRED_WORDS}", re.I)
# "Retired: box-a, box-b", "Decommissioned box-a": the words before the alias, past only a list of aliases.
RETIRED_BEFORE_RE = re.compile(rf"{RETIRED_WORDS}(?:\s*[:\u2013\u2014,-]?\s*|\s+(?:and|or|the)\s+)*$", re.I)
RETIRED_CLAUSE_RE = re.compile(r"[.;!?](?=\s|$)|\n")


def _retires(word: str, ahead: str, prior: str) -> bool:
    """Whether retirement word `word` (a RETIRED_WORDS match) retires its alias: not negated or still to come
    (`prior`, the clause before it), and a "do not use" only when bare (`ahead`, what follows it and the
    aliases it names): "do not use for builds", "Do not use box-a while ..." only limit its use."""
    if machines.NOT_YET_RE.search(prior):
        return False
    return not machines.DO_NOT_USE_RE.match(word) or bool(machines.BARE_USE_RE.match(ahead))


def charter_retired(text: str, known) -> set[str]:
    """The machines in `known` that Resources text `text` calls retired, decommissioned or a bare "do not
    use", in the same sentence as the alias (an older paragraph naming it as a resource does not bring it
    back)."""
    pat = {a: re.compile(rf"(?<![\w.-]){re.escape(a)}(?![\w-]|\.\w)") for a in known}
    any_alias = re.compile("|".join(f"(?:{r.pattern})" for r in pat.values()) or r"(?!)")
    word = re.compile(RETIRED_WORDS, re.I)
    out = set()
    for c in RETIRED_CLAUSE_RE.split(text):
        for a, r in pat.items():
            for m in r.finditer(c):
                listed = re.sub(r"^(?:\s*(?:,|\band\b|\bor\b)\s*)+", "", any_alias.sub(" ", c[m.end():]))
                before = any_alias.sub(" ", c[:m.start()])
                before = re.sub(r"(?:\s*(?:,|\band\b|\bor\b)\s*)+$", "", before)
                hits = []
                if x := RETIRED_AFTER_RE.match(c[m.end():]):
                    w = word.search(x.group())
                    hits.append((w.group(), c[m.end() + x.end():], c[:m.end() + w.start()]))
                if x := RETIRED_LIST_RE.match(listed):
                    w = word.search(x.group())
                    hits.append((w.group(), listed[x.end():], listed[:w.start()]))
                if x := RETIRED_BEFORE_RE.search(before):
                    w = word.match(before, x.start())
                    hits.append((w.group(), listed, before[:x.start()]))
                if any(_retires(*h) for h in hits):
                    out.add(a)
    return out


def charter_machines(charter: str, known) -> list[str]:
    """The machines in `known` that the charter's Resources section names somewhere no negation refuses,
    less those it calls retired (charter_retired)."""
    from .prompts import charter_sections
    text = "\n".join("\n".join(body) for head, body in charter_sections(charter)
                     if ends.section_name(head).lower().startswith("resources"))
    clauses = [c for c in CLAUSE_RE.split(text) if c.strip()]
    pat = {a: re.compile(rf"(?<![\w.-]){re.escape(a)}(?![\w-]|\.\w)") for a in known}
    any_alias = re.compile("|".join(f"(?:{r.pattern})" for r in pat.values()) or r"(?!)")
    gone = charter_retired(text, known)
    return sorted(a for a in known if a not in gone and any(not _alias_refused(c, m.start(), m.end(), any_alias)
                                                            for c in clauses for m in pat[a].finditer(c)))


def configured_names(cfg: dict) -> list[str]:
    """The project's own machine and resource names its config names (each a string): `machines.allowed`,
    `resources` keys and `shared_resources` entries. Wrong-typed values name nothing, so a hand-edited
    config (machines a string, shared_resources a string) neither crashes a reader nor turns the
    string's letters into names."""
    res = cfg.get("resources")
    shared = cfg.get("shared_resources")
    machines = cfg.get("machines")
    allowed = (machines or {}).get("allowed") if isinstance(machines, dict) else None
    names = [str(x) for x in (res if isinstance(res, dict) else {})]
    names += [x for x in (shared if isinstance(shared, list) else []) if isinstance(x, str)]
    names += [x for x in (allowed if isinstance(allowed, list) else []) if isinstance(x, str)]
    return names


def configured_machines(cfg: dict, known) -> list[str]:
    """The machines in `known` the project's config authorizes explicitly: `machines.allowed`, a
    `resources` limit or a `shared_resources` entry that is the alias or a resource on it
    (`<alias>-device`)."""
    names = configured_names(cfg)
    return sorted(a for a in known if any(n == a or n.startswith((a + "-", a + ":")) for n in names))


def live_machines(known) -> list[str]:
    """The machines in `known` whose list entry is not retired (machines.retired)."""
    return [a for a in known if not machines.retired(known.get(a) if isinstance(known, dict) else None)]


def project_machines(cfg: dict, known) -> list[str]:
    """A project's machines: those its config authorizes (configured_machines), never one whose list
    entry is retired. The charter's prose is never read: charterset moved its Resources list into
    `machines.allowed` once."""
    return configured_machines(cfg, live_machines(known))


def resource_machines(p) -> list[str]:
    """The machines in the user's list that are the project's (project_machines)."""
    try:
        cfg = p.raw_config()
    except Exception:
        cfg = {}
    return project_machines(cfg if isinstance(cfg, dict) else {}, machines.load())


def digest_lines(p, now: float | None = None) -> list[str]:
    """The open changes and conditions on the machines in `p`'s Resources, one line each, and each
    machine there without a recovery owner, named once per project."""
    return [line for _, line in digest_items(p, now)]


GAP_ITEM = "no_owner"   # digest_items' key of the line naming machines without a recovery owner


def _ends_itself(c: dict, p, now: float) -> bool:
    """Whether open entry `c` is another project's that ends by itself and needs nothing from `p`: a
    power-cycle intent, or a change with a set end time (no until-probe) that is not overdue yet. Its author
    is paged once it is overdue, and then it shows in full again."""
    return (c.get("by") != getattr(p, "name", None) and not overdue(c, now)
            and not c.get("probe"))


def digest_items(p, now: float | None = None) -> list[tuple[str, str]]:
    """digest_lines as (stable key, line): a change by its id, a condition by alias and condition, an
    outage by alias, so a reworded line keeps its key (the digest shows only new or reworded lines).
    Changes are clipped (DIGEST_LINE_CHARS); other projects' that end by themselves are one count per
    machine. Conditions and outages show in full."""
    now = time.time() if now is None else now
    mine = resource_machines(p)
    if not mine:
        return []
    known = machines.load()
    items, quiet = [], {}
    for c in changes(set(mine)):
        if _ends_itself(c, p, now):
            quiet[c["alias"]] = quiet.get(c["alias"], 0) + 1
        else:
            items.append((f"change:{c.get('id')}", change_line(c, now, p, clip=DIGEST_LINE_CHARS)))
    items += [(f"others:{a}", f"{a}: {n} more open change{'s' if n > 1 else ''} by other projects that end by "
               f"themselves (`ttp machines change list {a}`)") for a, n in sorted(quiet.items())]
    for key, c in conditions().items():
        if c.get("condition") not in CONDITIONS:
            continue   # informational facts have no recovery-owner action
        if c.get("alias") in mine:
            owner = (known.get(c["alias"]) or {}).get("recovery_owner")
            held = (c.get("page") or {}).get("held")
            hush = (c.get("page") or {}).get("quiet")
            items.append((f"condition:{key}",
                          f"{c['alias']} {c['condition']} since {ends.shown(c['first'], p)} (seen by "
                          f"{', '.join(c.get('seen_by', []))}; recovery owner: {owner or 'none set'}"
                          + (f"; page held: {held['by']}'s heal check sees it healthy" if held else "")
                          + (f"; not escalated: {hush}" if hush else "")
                          + (f"; acting now: {acting_now(c)}" if not held and not hush else "") + ")"))
    items += [(f"outage:{a}", outage_line(a, o, p)) for a, o in sorted(outages(now).items()) if a in mine]
    named = list(p.db.kv(GAP_KV) or [])
    gaps = [a for a in mine if not (known.get(a) or {}).get("recovery_owner") and a not in named]
    if gaps:
        items.append((GAP_ITEM, "No recovery owner set for " + ", ".join(gaps) + ": a long down or held condition "
                      "there reaches nobody. Set one: `ttp machines set <alias> --owner <project> "
                      "[--fallback <project>]` (named once)."))
        p.db.set_kv(GAP_KV, named + gaps)
    return items


def review_lines(p, now: float | None = None) -> list[str]:
    """For the daily review: each outage of the last day on a machine in `p`'s Resources (or one it is the
    recovery owner or fallback of) that was not paged, and why; one line per machine."""
    now = time.time() if now is None else now
    known = machines.load()
    mine = set(resource_machines(p)) | {a for a, m in known.items()
                                        if p.name in (m.get("recovery_owner"), m.get("recovery_fallback"))}
    doc = _read(ROUTES, {"conditions": {}})
    got = doc.get("quiet") or {}
    renewed = [f"{a} known outage kept open by its end-when probe: renewed {r.get('count')} time(s), now until "
               f"{ends.shown(float(r.get('until') or 0), p)}; not paged"
               for a, r in sorted((doc.get(OUTAGE_RENEWED) or {}).items()) if isinstance(r, dict) and r.get("by") == p.name
               and now - float(r.get("at") or 0) < REVIEW_S]
    return renewed + [f"{a} {q.get('condition')} since {ends.shown(float(q.get('first') or 0), p)} (seen by "
            f"{', '.join(q.get('seen_by') or []) or '?'}), last {ends.shown(float(q['at']), p)}: not paged: {q.get('why')}"
            for a, q in sorted(got.items()) if a in mine and isinstance(q, dict)
            and now - float(q.get("at") or 0) < REVIEW_S]


def task_lines(p) -> list[str]:
    """For the daily review: each open entry project `p` made whose until-task is over (done, failed,
    cancelled or gone) and that nobody undid and closed yet; one line each."""
    return [f"{change_line(c, where=p)} (task over: {why}; undo it and `ttp machines change close {c['id']}`, or "
            f"re-extend it for a continuation: `ttp machines change edit {c['id']} --until-task <id>`)"
            for c in changes() if c.get("by") == p.name and c.get("until_task")
            and (why := task_over(p, c["until_task"]))]
