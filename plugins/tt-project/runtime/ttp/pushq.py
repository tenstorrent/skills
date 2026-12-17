# SPDX-FileCopyrightText: © 2026 Tenstorrent USA, Inc.
# SPDX-License-Identifier: Apache-2.0
"""The daemon's push queue (`delivery.push_queue`). A review that passes hands off the commits it
approves (`"push": [{"branch", "head"}]`) instead of running `ttp push`. The daemon pins each one at
refs/ttp/push/<id>, starts one detached `ttp push --batch <marker>` for several approvals, and
closes the reviews from what that process writes into its marker. None of it runs a model.

Rows in push_queue are the source of truth; each batch has a push_batches row and a marker under
state/pushes/. A review task waits in the status `pushing` while its rows are in the queue."""
from __future__ import annotations

import hashlib
import json
import os
import re
import subprocess
import sys
import time
from pathlib import Path
from typing import Any, Callable

from . import (   # one name per line: two changes adding names merge without a conflict
    checkcap,
    checkdirs,
    batch,
    carry,
    chatdigest,   # the chat's status pace: a routine hand-off waits for its next status post
    codearm,
    conflictfix,
    coordinator as coord,
    cyclenotice,
    envfault,
    handback,
    landed,
    lanewait,
    locks,
    msgparts,
    obligations,
    overlap,
    postland,
    alerts,
    prhead,
    push,
    pushclaim,
    relaylag,
    release,
    replymsg,
    reviewcap,
    reviewreuse,
    runner,
    scopehold,
    setupfault,
    sharedchecks,
    slop,
    stepclock,
    syntaxfault,
    timefmt,
    upstream,
    urgent,
)
from .db import (
    OPEN_TASKS,
    TERMINAL_TASK_STATES,
    BranchIndex,
    continues_id,
    dependency_ids,
    dump_result,
    load_result,
    pin_of,
    review_subject,
    reviewed_ids,
)
from . import gitmemo
from .landed import on_branch
from .project import (
    Project,
    nice_level,
    push_allowed,
    push_queue_on,
    renice,
    write_json,
)
from .worktree import FORK_POINT_REF, fix_branches, named_refs
from .util import read_dict, task_labels

# `ttp express <task|head> --why <text>`: one small, urgent, reviewed change lands alone, now.
#
# The short path for a small urgent change: it does not wait for the push queue's next batch, or behind
# one. express_eligible() decides it, model-free, and refuses with every reason that fails:
#
# - delivery.express is not off (default on);
# - an independent review approved this head (an `approved` push_queue row);
# - the change is urgent: its review or the reviewed task has priority 1 or an `urgent:` line, answers a
#   user's chat or owns an open user order (urgent.covers_urgent, urgent.user_ordered);
# - its diff from the target is small: at most delivery.express_max_lines changed lines (MAX_LINES) in at
#   most delivery.express_max_files files (MAX_FILES).
#
# express_start() hands that one row to start() as a one-entry batch marked "express", so it goes through the
# same push path as every batch (the push branch, never --force, the leak scan, one version bump and
# changeset). The batch (batch.Batch) checks beside a running batch rather than behind it, runs the smoke
# push checks with each pytest check narrowed to the tests the diff reaches (testpick.narrow), judges a
# failure against the unchanged tip as every batch does (one the tip shares does not block), and rebases
# onto the moved tip before it pushes. After it lands, postland runs the full push checks and the
# post-landing checks on it; a failure there reverts that one commit forward.

EXPRESS_KEY, EXPRESS_LINES_KEY, EXPRESS_FILES_KEY = "express", "express_max_lines", "express_max_files"
EXPRESS_MAX_LINES, EXPRESS_MAX_FILES = 200, 8
EXPRESS_PREFIX = "express-"   # the batch id of an express landing (postland runs its full checks)


def express_settings(d: dict) -> tuple[bool, int, int]:
    """(on, max changed lines, max files) from the delivery settings `d`."""
    on = str(d.get(EXPRESS_KEY, True)).strip().lower() not in ("0", "false", "no", "off", "none")

    def num(k: str, dflt: int) -> int:
        try:
            return max(0, int(d.get(k, dflt)))
        except (TypeError, ValueError):
            return dflt
    return on, num(EXPRESS_LINES_KEY, EXPRESS_MAX_LINES), num(EXPRESS_FILES_KEY, EXPRESS_MAX_FILES)


def express_find(db, ref: str) -> dict | None:
    """The approved queue row `ref` names: a task id (the review, the reviewed task it depends on, or the
    task whose branch it is) or a head sha (7+ hex digits); the newest first."""
    ref = str(ref).strip().lstrip("#")
    rows = db.q("SELECT * FROM push_queue WHERE status='approved' ORDER BY id DESC")
    for r in rows if ref.isdigit() else ():
        task = db.task(int(r["task"])) or {"depends_on": None}
        if int(ref) == r["task"] or str(r["branch"]).startswith(f"ttp/t{ref}-") \
                or int(ref) in dependency_ids(task):
            return r
    # a sha prefix, all digits too (one in about 40 eight-digit prefixes is)
    hexed = len(ref) >= MIN_SHA_PREFIX and all(ch in "0123456789abcdef" for ch in ref.lower())
    return next((r for r in rows if hexed and str(r["head"]).startswith(ref.lower())), None)


def _express_urgent(p: Project, row: dict) -> bool:
    db = p.db
    owners = set(obligations.owner_due(db))
    review = db.task(int(row["task"]))
    tasks = [review] + [db.task(d) for d in dependency_ids(review or {"depends_on": None}) if isinstance(d, int)]
    return urgent.covers_urgent(db, review) or any(urgent.user_ordered(t, owners) for t in tasks if t)


def express_size(repo: Path, tip: str, head: str) -> tuple[int, int] | None:
    """(changed lines, files) of `head` against its merge base with `tip`; None when git cannot tell."""
    r = push._git(repo, "diff", "--numstat", "--no-renames", f"{tip}...{head}")
    if r.returncode != 0:
        return None
    lines = files = 0
    for ln in r.stdout.splitlines():
        a, _, rest = ln.partition("\t")
        d, _, _path = rest.partition("\t")
        files += 1
        lines += (int(a) if a.isdigit() else 0) + (int(d) if d.isdigit() else 0)
    return lines, files


def _express_ended(p: Project) -> set[str]:
    """The express batches the queue has not finalized yet that have ended (their rows still `batched`)."""
    rows = p.db.q("SELECT id, marker FROM push_batches WHERE finalized IS NULL")
    return {b["id"] for b in rows if is_express(b["id"])
            and (not (got := alive(Path(b["marker"])))[0] or got[1].get("outcome"))}


def _event_alert(p: Project) -> Callable:
    """finalize's alert outside the daemon: each alert a queued event for the coordinator, not lost."""
    return lambda key, text, severity="high", **_: _event(p.db, None, key, text, True, severity)


def express_eligible(p: Project, ref: str, row: dict | None = None) -> tuple[dict | None, list[str]]:
    """(the approved row `ref` names, or `row` itself, the reasons it may not go express: empty when it may)."""
    d = p.config().get("delivery") or {}
    on, max_lines, max_files = express_settings(d)
    why = [] if on else [f"delivery.{EXPRESS_KEY} is off"]
    row = row or express_find(p.db, ref)
    if row is None and (ended := _express_ended(p)):
        # an express batch that stopped hands its rows back now, not at the daemon's next tick
        finalize(p, alert=_event_alert(p), only=ended)
        row = express_find(p.db, ref)
    if row is None:
        return None, why + [f"no approved head for {ref}: an independent review must pass it first"]
    if not _express_urgent(p, row):
        why.append(f"task #{row['task']} is not urgent (priority 1, an `urgent:` line or a user's order)")
    remote, _, branch = str(row["target"]).partition("/")
    tip = push._fetch(p.root, remote, branch) if remote and branch else ""
    got = express_size(p.root, tip, row["head"]) if tip else None
    if got is None:
        why.append(f"cannot read the diff of {str(row['head'])[:10]} from {row['target']}")
    else:
        lines, files = got
        if lines > max_lines or files > max_files:
            why.append(f"{lines} changed lines in {files} files is over delivery.{EXPRESS_LINES_KEY} {max_lines} "
                       f"or delivery.{EXPRESS_FILES_KEY} {max_files}")
    return row, why


def express_start(p: Project, row: dict, why: str, now: float | None = None) -> str | None:
    """The express batch's id once it runs, or None when its row was taken meanwhile."""
    return start(p, [row], str(row["target"]), now, extra={EXPRESS_KEY: {"why": why, "row": row["id"]}},
                       prefix=EXPRESS_PREFIX)


def express_live(p: Project) -> bool:
    """Whether an express landing's process runs now: one at a time per project."""
    return any(alive(m)[0] for m in (p.state / push.DETACHED).glob(f"{EXPRESS_PREFIX}*.json"))


AUTO_KV, AUTO_TRIES = "express_auto", 2


def express_auto(p: Project, name: str, log=lambda m: None, now: float | None = None) -> str | None:
    """The push queue's tick (pushq.schedule), before it starts a regular batch: an urgent approval for
    target `name` that may go express (eligible) starts alone at once, whether or not a regular batch
    runs; that batch is not waited for (its own worktree, no push lock, its own checks slot) and
    rebases onto the landed tip before it pushes. A head refused or tried AUTO_TRIES times is not looked
    at again (the kv AUTO_KV), so a refused one costs one fetch, not one per tick."""
    db = p.db
    if not express_settings(p.config().get("delivery") or {})[0]:
        return None
    hot = urgent.approvals_waiting(db, name)
    if not hot or express_live(p):
        return None
    seen = db.kv(AUTO_KV) or {}
    for qid in hot:
        row = db.one("SELECT * FROM push_queue WHERE id=?", (qid,))
        if not row:
            continue
        key = f"{qid}:{row['head']}"
        if seen.get(key, 0) >= AUTO_TRIES:
            continue
        _, why = express_eligible(p, str(qid), row)
        seen[key] = AUTO_TRIES if why else seen.get(key, 0) + 1
        db.set_kv(AUTO_KV, dict(list(seen.items())[-50:]))
        if why:
            log(f"push queue: urgent approval {qid} goes with the next batch, not express: " + "; ".join(why))
            continue
        bid = express_start(p, row, f"urgent approval {qid}, started by the push queue", now)
        if bid:
            log(f"push queue: express {bid} lands urgent approval {qid} ({str(row['head'])[:10]}) alone, "
                "ahead of any running or queued batch")
            return bid
    return None


def express_wait(p: Project, bid: str, timeout_s: float, poll_s: float = 1.0) -> dict:
    """The batch's marker once its process ended (or `timeout_s` passed), applied to the queue."""
    marker = p.state / push.DETACHED / f"{bid}.json"
    end = time.time() + timeout_s
    live, m = alive(marker)
    while live and time.time() < end:
        time.sleep(poll_s)
        live, m = alive(marker)
    if not live:
        finalize(p, alert=_event_alert(p))
    return m


def is_express(batch_id: str) -> bool:
    return str(batch_id or "").startswith(EXPRESS_PREFIX)


def express_main(p: Project, ref: str, why: str, dry_run: bool = False, wait_s: float = 0.0, say=print) -> int:
    """The `ttp express` command: 0 started (or landed with a wait), 2 refused, 1 failed."""
    if not str(why or "").strip():
        say("ttp express: --why is required (what makes it urgent)")
        return 2
    row, refused = express_eligible(p, ref)
    if refused:
        say("ttp express: refused: " + "; ".join(refused))
        return 2
    if dry_run:
        say(f"ttp express: queue row {row['id']} ({str(row['head'])[:10]}, task #{row['task']}) may land express")
        return 0
    bid = express_start(p, row, why)
    if not bid:
        say(f"ttp express: queue row {row['id']} was taken by a batch meanwhile")
        return 1
    say(f"ttp express: {bid} lands {str(row['head'])[:10]} alone on {row['target']}; the full checks run after it")
    if wait_s <= 0:
        return 0
    m = express_wait(p, bid, wait_s)
    out = str(m.get("outcome") or "running")
    say(f"ttp express: {bid}: {out}" + (f" {m['pushed_sha'][:10]}" if out == "pushed" and m.get("pushed_sha") else "")
        + (f": {m['message']}" if m.get("message") else ""))
    return 0 if out == "pushed" else 1

REF_PREFIX = "refs/ttp/push/"   # + row id: pins the approved commit until its row is settled
LANDED_REF = "refs/ttp/landed/"   # + row id: a landed row's head, kept once its pin goes so a replay can rebuild its range
LANDED_DAYS = 90                  # how long a landed head stays kept after its row settled
KV = "push_queue"               # kv: {"backoff_until", "deaths", "bad_tip": {"tip", "fails", "tried", "at", ...}, "tips_told"}
CYCLE_SAID_KEY = "push_queue_cycle_said"   # kv: the announced power cycle a held batch start was logged for
DEFAULT_BATCH_S = 300           # delivery.push_batch_s: the oldest approval waits at most this long for running reviews
DEFAULT_BATCH_MAX = 8           # delivery.push_batch_max: start at once with this many (no longer a batch's most: one train takes every approval)
DEFAULT_MIN_GAP_S = 1800        # delivery.push_min_gap_s: after a batch that did not end clean, the least time to the next start
DEFAULT_ENV_GAP_S = 60          # delivery.push_env_gap_s: the gap after an env_fault batch (a check host or runner was missing, no code failed)
DEFAULT_BAD_TIP_RETRY_S = 1800  # delivery.push_bad_tip_retry_s: approvals all tried on a known-bad tip run again after this
CLEAN_OUTCOMES = ("pushed", "landed", "nothing")   # the tip passed and the push went: no gap after these
FAST_PRIORITY = 2               # an approval of this priority or better goes in the next batch, ahead of routine ones (fast_ids)
DEFAULT_AGE_S = 14400           # delivery.push_age_s: an approval sorts one priority better per this many seconds waited (_approved_rows; 0 = off)
OPEN_ROWS = ("approved", "batched", "held")   # rows approved but not landed nor sent back
# delivery.push_solo_paths: git pathspecs; a batch takes at most one routine approval whose change touches
# them (fast ones are never held). Off by default: two prompt changes that fit a size cap alone but not
# together are found by the batch's cap probes (batch._caps) and the breaking one goes back to be trimmed,
# so serialising them only made every prompt change wait one batch per earlier one.
TRIM_EVENT = "its review runs again as a light trim-to-fit fix"   # counts them per review
SOLO_PATHS: tuple[str, ...] = ()
TIP_FAILS = 2                   # tip_failed batches in a row on one tip before it is known bad: alerted, never checked alone
BAD_TIP_ALERT = "push_tip_failing"   # the keyed alert while the push branch tip is known bad (alerts.holds)
TORN_ALERT = "push_script_torn"   # keyed per check (torn_key) while its batches keep being held script_torn (alerts.holds)
DEFAULT_TORN_AFTER = 3          # delivery.push_script_torn_escalate_after: script_torn holds of one check in a row before it (0 = off)
TORN_RUNS = 10                  # batch ids kept per check
SETUP_ALERT = "push_setup_fault"   # keyed per check (setup_key) while its batches keep being held setup_fault (alerts.holds)
DEFAULT_SETUP_AFTER = 3         # delivery.push_setup_fault_escalate_after: setup_fault holds of one check in a row before it (0 = off)
BACKOFF_STEP_S = 300            # a dead batch's rows wait 5 min per try ...
BACKOFF_MAX_S = 1800            # ... and at most 30 min
AUTH_PROBE_S = 120.0            # after a push rejected for authentication, push access is checked this often
AUTH_RE = re.compile(r"could not read (?:Username|Password)|Authentication failed|Permission denied \(publickey|"
                     r"Invalid username or password|terminal prompts disabled|requested URL returned error: 40[13]",
                     re.I)   # a push rejection that is the credential's, not the change's
DYING_AFTER = 3                 # batches that die in a row before push_queue_dying is raised
REACH_RE = re.compile(r"cannot reach|unable to access|Could not resolve|Failed to connect|Connection (?:timed out|refused|"
                      r"reset|closed)|Network is unreachable|Operation timed out|early EOF", re.I)   # the remote, not the change
SAME_FAIL_AFTER = 2             # pushes or batches in a row failing to one target the same way before push_same_failure
SAME_FAIL_HOLD_S = 6 * 3600     # an unchanged queue held on a same failure that no probe can clear is tried again after this
URGENT_WAIT_S = 900.0           # an urgent approval waiting this long behind a running batch raises push_urgent_waiting
TIP_FIX_RE = re.compile(r"\bfix(?:es|ing)?\b[^.\n]{0,80}?\b(?:tip|pre-?existing (?:test )?failures?|failing tests?)\b",
                        re.I)   # a spec or hand-off saying its change fixes the failing tip
DEFAULT_LANDING_ALERT_H = 4     # delivery.push_landing_alert_h: approvals waiting this long with no landing alert (high)
LANDING_ALERT = "push_not_landing"   # the keyed alert while nothing lands despite batches (alerts.holds)
NO_BATCH_ALERT = "push_no_batch"   # the keyed alert while approvals wait and no batch runs (alerts.holds)
NO_BATCH_S = 900                # ... raised once approvals waited this long with no batch running
TURN_TTL_S = 120                # a reserved push turn (reserve_turn) lapses unless the tick renews it within this
TURN_MAX_S = 900                # ... and never holds single pushes back longer than this in all
UNREACH_ALERT = "push_target_unreachable"   # the keyed alert while the target's remote cannot be reached (alerts.holds)
UNREACH_AFTER = 3               # batches in a row that could not reach the target's remote before the queue stops and alerts
UNREACH_PROBE_S = 1800          # ... then the remote is asked this often, model-free, instead of starting batches
UNREACH_PROBE_TIMEOUT_S = 20    # ... each ask bounded, as the tick waits for it
UNREACH_RE = re.compile(r"cannot (?:reach|fetch) ")   # a batch error that is the remote's (push.why_refused, batch.push_phase)
REMOTE_UP_S = 120               # a remote that answered the pre-batch probe is not asked again this soon
REMOTE_DOWN_GAP_S = 60          # one that did not answer is asked again at most this often, until it does
REMOTE_PROBE_TIMEOUT_S = 15     # ... each ask bounded, as the tick waits for it
LANDED_OUTCOMES = ("pushed", "landed")   # batch outcomes that put the approvals on the push branch
DEPLOY_ALERTED = "deploy_alerted"   # deploy.ALERTED: the last deploy alert, by commit
RERUN_START_S = 900              # a receipt's rerun that has not taken it up in this long never started
MAX_RESUMES = 1                 # respawns of an after_push that died (a reboot killed the deploy)
RECOVER_S = 1800                # a batch that died mid-push: how long its remote may stay unreadable
RECOVER_GAP_S = 120             # ... asked at most this often meanwhile
RECOVER_FETCH_S = 20            # ... each fetch bounded, as the tick waits for it
REFUSAL_TIMEOUT_S = 30          # the approval asks the remote for its default branch; never hang the tick
DEFAULT_BRANCH_TTL_S = 3600     # ... and remembers the answer per remote this long (one ask, not one per approval)
DEFAULT_BRANCH_RETRY_S = 300    # an unreachable remote is asked again after this, not on every approval
DEFAULT_BRANCH_KV = "default_branch:"   # + remote: {"until", "branch"}, so a restart does not start cold
ABSENT_TTL_S = 300              # _absent's answer, asked before a transaction, is read inside it this long
AFTER_PUSH_OFF = "after_push_off"   # kv: true while after_push is unset (alerts.holds)
AFTER_PUSH_OK = "after_push_ok_at"  # kv: when an ordinary push's after_push last succeeded (alerts.holds)
TIPS_TOLD = 20                  # tip_failed shas remembered, so each tip is reported once
FLAKY_EVENT = "push_flaky_test"   # a batch's failing tests passed on a rerun at the same head (batch._flaky)
FLAKY_TOLD_S = 86400.0          # a flaky test id is reported once in this long ("flaky_told")
DROPPED_EVENT = "push_dropped_as_resolved"   # a batch left out a commit only on a landing's conflict resolution
# An approval whose head is built on another review's approved head that was sent back (conflict or
# failed checks) waits for that review to land its rework (push.landed_heads then drops the stale
# copies), not tried and sent back with it: at most this long after the send-back, and only while
# that review is open and has no open approval containing the old head (one the batch stacks as usual).
DEP_SENT_BACK = ("conflict", "check_failed")
DEP_WAIT_S = 7200
STACK_ROWS = 12                 # the newest open rows status reads for the stack depth (stack_depth)
STACK_GIT_S = 5                 # ... each ancestry check bounded, as `ttp status` and the web app wait for it
PCT = 100                       # percent: the conflict shares status shows
PATCH_ID_FIELDS = 2             # fields of a `git patch-id` line: the patch id and its commit
MIN_SHA_PREFIX = 7              # the shortest ref read as a sha prefix
TURN_RENEW_DIV = 4              # a reserved push turn is renewed once this fraction of TURN_TTL_S has passed
RATE_S = 86400                  # status counts the batches that landed approvals in this long
ROW_RESULTS = ("pushed", "landed", "conflict", "check_failed", "requeued", "refused", "scope_held")
AFTER_STATES = ("ok", "failed", "timeout", "killed", "skipped", "superseded")
DEFAULT_RETRY_S = 300           # delivery.after_push_retry_s: how often a deferred after_push (exit 75) runs again
DEFAULT_DEFER_ALERT_H = 24      # delivery.after_push_defer_alert_h: a deferral open this long tells the coordinator
STATS_S = 7 * 86400            # the conflict counts `ttp push --queue` and the web app show cover this long
INHERIT_WINDOW_S = 30 * 86400  # reviews finished this long ago at most tell which branches were rejected
INHERIT_GIT_S = 30             # each git call of that check, bounded, as the tick waits for it
# The tasks a review's earlier valid approval accepted under "inherited" (kept in its result by the
# daemon): a later approval by the same review (after a push conflict) keeps them for its lineage.
JUDGED_KEY = "inherited_judged"
RESOLVES_MAX = 20               # upstream note fingerprints one approval may resolve (a hand-off's `resolves`)
MIN_S = 60                      # seconds in the units messages show durations in
HOUR_S = 3600
DAY_S = 86400
AGE_MIN_UNTIL_S = 2 * HOUR_S    # _age_text: a duration shorter than this reads in minutes ...
AGE_H_UNTIL_S = 2 * DAY_S       # ... then in hours up to this, then in days
GIT_TIMEOUT_S = 120             # a git call bounded by no caller's own limit
PUSH_PROBE_GIT_S = 60           # the dry-run push that checks push access (_auth_probe)
PATCH_GIT_S = 60                # the cherry-pick walk that finds a head's patches on the tip (_patch_on)
TOUCH_GIT_S = 30                # the log that tells whether old..new changes some files (touches)
MEMO_MAX = 512                  # entries a per-(tip, head) git answer cache keeps before it starts over
ANC_MEMO_MAX = 2048             # ... and the ancestry cache (_ancestor)
BASES_WALK_MAX = 20             # tasks a continues chain is followed through for its start points (_fork_bases)
REBASE_WALK_MAX = 50            # ... and for an open rebase of a review (auto_rebase)
TAIL_LINES = 20                 # log lines a batch failure quotes ...
BRIEF_TAIL_LINES = 5            # ... and a one-line reason quotes
MARKER_READS = 3                # marker reads alive makes while its lock field keeps changing
NO_PRIORITY = 9                 # the batch-order priority of a row whose task has none (_prio)
DEFAULT_PRIORITY = 5            # a task's priority when it has none
DEFAULT_MAX_ATTEMPTS = 3        # a task's attempts when it names none
DEFAULT_TASK_USD = 8.0          # a daemon task's budget when budget.task_default_usd names none for its tier
SHA_MATCH_MIN = 7               # the shortest sha prefix two commit names must share to be one commit
TEST_NAME_MIN = 6               # the shortest failing test name a spec or hand-off is matched on
IDENT_FIELDS = 5                # fields per commit in _tip_idents' log: sha, name, email, date, committer time + files
SUMMARY_LAST = 5                # batches summary lists
ENTRIES_LIMIT = 50              # queue entries the web app lists
QUEUE_TEXT_LAST = 10            # batches `ttp push --queue` lists
RETRY_MIN_S = 60                # the least delivery.after_push_retry_s may be
_HEX40 = re.compile(r"[0-9a-f]{40}")
REBASE_LABEL = "push_rebase:"   # + the conflicting head: a review the daemon queued to rebase it (auto_rebase)
REBASE_AFTER = 2                # the conflicting batch at which a review leaves batching for a rebase task
_children: dict[str, subprocess.Popen] = {}   # batch processes this daemon started, reaped by finalize
_tip_head_seen: dict[tuple[str, str, str], Any] = {}   # (kind, tip, head): a git answer about tip..head (_remember_tip_head)
_anc_seen: dict[tuple[str, str], bool] = {}   # (a, b): a is an ancestor of b (_ancestor); commits never change
_recover_asked: dict[str, float] = {}         # batch id: when its remote was last asked (_recover_batch)
# What the remote answered, until a time: (root, remote) -> (until, default branch) (_default_branch);
# (root, remote, branch) -> (until, absent, why) (_absent)
_remote_seen: dict[tuple[str, ...], tuple] = {}


# settings -----------------------------------------------------------------------------------------
def _delivery(p: Project, cfg: dict | None = None) -> dict:
    return (cfg if cfg is not None else p.config()).get("delivery") or {}


def _num(v: Any, default: float, cast: Callable, low: float):
    try:
        return max(low, cast(v)) if v is not None else default
    except (TypeError, ValueError):
        return default


def enabled(p: Project, cfg: dict | None = None) -> bool:
    """The queue is on, the project allows pushing and has a push branch: project.push_queue_on,
    which also picks the review prompt's push section, so the daemon and the reviews agree."""
    return push_queue_on({"delivery": _delivery(p, cfg)})


def target(p: Project) -> tuple[str, str] | None:
    """(remote, branch) of `delivery.push_branch`, or None when it is not set."""
    try:
        return push.target(p, p.root)
    except ValueError:
        return None


def _git(p: Project, *args: str, timeout: float = GIT_TIMEOUT_S, **kw) -> subprocess.CompletedProcess:
    # Within a daemon tick step or finish transaction gitmemo caps it (check_approval runs in one).
    return gitmemo.run(["git", "-C", str(p.root), *args], text=True, capture_output=True,
                       timeout=timeout,
                       stdin=subprocess.DEVNULL, env={**os.environ, "GIT_TERMINAL_PROMPT": "0"}, **kw)


def _asks(p: Project, ask: bool | None) -> bool:
    """Whether a lookup may ask the remote: never while a write transaction is open (it would hold the
    lock as long as the network takes), so it reads the answer prefetch_remote left before it opened."""
    return (not p.db.conn.in_transaction) if ask is None else ask


def _default_branch(p: Project, remote: str, now: float | None = None, ask: bool | None = None) -> str | None:
    """The remote's default branch, None when unknown. One `git ls-remote` (up to REFUSAL_TIMEOUT_S)
    per remote and DEFAULT_BRANCH_TTL_S (DEFAULT_BRANCH_RETRY_S while it fails): many approvals in
    one tick must not each wait on the network. The answer is kept in the project's kv too, so a
    restarted daemon does not ask again. Inside a transaction (see _asks) only the kept answer counts."""
    now = time.time() if now is None else now
    key = (str(p.root), remote)
    hit = _remote_seen.get(key)
    if not (hit and hit[0] > now):
        kept = p.db.kv(DEFAULT_BRANCH_KV + remote)
        if isinstance(kept, dict) and isinstance(kept.get("until"), (int, float)):
            hit = _remote_seen[key] = (kept["until"], kept.get("branch"))
    if hit and hit[0] > now:
        return hit[1]
    if not _asks(p, ask):
        return None   # unknown: as an unreachable remote, it refuses nothing (the batch asks again)
    try:
        ls = _git(p, "ls-remote", "--symref", remote, "HEAD", timeout=REFUSAL_TIMEOUT_S)
    except (OSError, subprocess.SubprocessError):
        ls = None
    found = None
    if ls is not None and ls.returncode == 0:
        found = ""
        for line in ls.stdout.splitlines():
            ref = line[5:].split("\t")[0] if line.startswith("ref: ") else ""
            if ref.startswith("refs/heads/"):
                found = ref[len("refs/heads/"):]
                break
    until = now + (DEFAULT_BRANCH_RETRY_S if found is None else DEFAULT_BRANCH_TTL_S)
    _remote_seen[key] = (until, found)
    p.db.set_kv(DEFAULT_BRANCH_KV + remote, {"until": until, "branch": found})
    return found


def _approval_refusal(p: Project, remote: str, branch: str, allow: bool = False) -> str:
    """push.why_refused for the daemon: the same rules, bounded in time. An unreachable remote does not
    refuse here: the batch asks again before it pushes, and a network blip must not fail a review.
    `allow` (push.allow_protected) lets main, master and the remote's default branch through."""
    if branch in push.PROTECTED and not (allow and branch != "HEAD"):
        return f"refusing to push to {remote}/{branch}" + (f": {push.PROTECTED_HINT}" if branch != "HEAD" else "")
    if not allow and _default_branch(p, remote) == branch:
        return f"refusing to push to {remote}/{branch}, the remote's default branch: {push.PROTECTED_HINT}"
    return ""


def _auth_back(p: Project, st: dict, remote: str, branch: str, now: float) -> bool:
    """After a push rejected for authentication (st["auth_wait"]), whether push access works again: a
    model-free dry-run push of the branch to itself (_auth_probe), at most every AUTH_PROBE_S and never in
    a write transaction. Once it works the backoff ends, so the next batch starts at once, and the
    push_rejected alert clears (alerts.holds reads "auth_ok_at")."""
    aw = st.get("auth_wait")
    if not isinstance(aw, dict) or p.db.conn.in_transaction:
        return False
    if now - float(aw.get("probed") or aw.get("at") or 0) < AUTH_PROBE_S:
        return False
    aw["probed"] = now
    ok = _auth_probe(p, remote, branch)
    if ok:
        st.pop("auth_wait", None)
        st.pop("backoff_until", None)
        st["auth_ok_at"] = now
        _event(p.db, None, "push_auth_ok", f"push access to {remote}/{branch} works again: the push queue "
                                           f"retries now", queued=False)
    p.db.set_kv(KV, st)
    return ok


def _auth_probe(p: Project, remote: str, branch: str) -> bool:
    """Whether git may push to `remote` again: `git push --dry-run` of the branch's remote-tracking ref
    onto itself authenticates as a push does and changes nothing. A refusal past authentication (a
    non-fast-forward) counts as working; a network or credential failure does not."""
    try:
        r = _git(p, "push", "--dry-run", "--porcelain", remote,
                 f"refs/remotes/{remote}/{branch}:refs/heads/{branch}", timeout=PUSH_PROBE_GIT_S)
    except (OSError, subprocess.SubprocessError):
        return False
    out = f"{r.stdout or ''}\n{r.stderr or ''}"
    return r.returncode == 0 or (not AUTH_RE.search(out) and "rejected" in out)


def _fail_sig(text: str) -> str:
    """A failure message with what changes between tries (shas, numbers, times) taken out: two
    failures with the same sig failed the same way."""
    t = re.sub(r"\b[0-9a-f]{7,40}\b", "<sha>", str(text or ""))
    return re.sub(r"\s+", " ", re.sub(r"\d+", "N", t)).strip()[:200]


def _queue_key(rows: list[dict]) -> str:
    """What a batch would take: the approvals' ids and heads; a change ends a same-failure hold."""
    return hashlib.sha1(json.dumps(sorted([r["id"], r["head"]] for r in rows)).encode()).hexdigest()[:16]


def _fail_streak(db, st: dict, target: str, outcome: str, why: str, now: float, tip: str | None) -> str | None:
    """Count a push or batch to `target` that failed before landing (died, error, rejected) in
    st["fail_streak"]. The SAME_FAIL_AFTER-th one in a row failing the same way (_fail_sig) returns the
    text of the one push_same_failure event for it, and due holds the queue on it (_same_held) instead
    of retrying blindly every backoff; None otherwise. Any other outcome ends the streak (_apply)."""
    sig = _fail_sig(why)
    fs = st.get("fail_streak") if isinstance(st.get("fail_streak"), dict) else {}
    if fs.get("target") == target and fs.get("sig") == sig:
        fs["count"] = int(fs.get("count") or 0) + 1
    else:
        fs = {"target": target, "sig": sig, "count": 1, "since": now}
    fs.update(why=str(why)[:600], outcome=outcome, last=now, probed=now,
              key=_queue_key(db.q("SELECT id, head FROM push_queue WHERE status='approved'")), tip=tip or None)
    fs["reach"] = bool(REACH_RE.search(why) or AUTH_RE.search(why))
    st["fail_streak"] = fs
    if fs["count"] < SAME_FAIL_AFTER:
        return None
    fs["told"] = now    # due holds on it (_same_held)
    if fs.get("told_sig") == sig:
        return None     # one event per failure: a retry failing the same way only holds again
    fs["told_sig"] = sig
    return (f"The last {fs['count']} push batches to {target} failed the same way ({outcome}): {fs['why']}. "
            f"Failing since {time.strftime('%Y-%m-%d %H:%M %Z', time.localtime(float(fs['since'])))}. The queue "
            f"no longer retries on a timer: " + (
                f"it retries once a dry-run push to the remote works (checked every {AUTH_PROBE_S / MIN_S:g} min)."
                if fs["reach"] else
                f"it retries when the tip or the approvals change, or after {SAME_FAIL_HOLD_S // HOUR_S} h.")
            + " Fix the cause (the remote, the host's network or credential, or the batch's error) to land now.")


def _same_held(p: Project, st: dict, remote: str, branch: str, rows: list[dict], tip: str, now: float) -> str:
    """Why due holds the queue on a same failure st["fail_streak"] told the coordinator about (_fail_streak),
    or "" once it may run: for a remote that could not be reached or authenticated, once a model-free
    dry-run push works (_auth_probe, at most every AUTH_PROBE_S, never in a transaction); for any other
    failure, once the tip or the approvals change or SAME_FAIL_HOLD_S passed."""
    fs = st.get("fail_streak")
    if not isinstance(fs, dict) or not fs.get("told") or fs.get("target") != f"{remote}/{branch}":
        return ""
    if fs.get("reach"):
        ok = False
        if not p.db.conn.in_transaction and now - float(fs.get("probed") or 0) >= AUTH_PROBE_S:
            fs["probed"] = now
            ok = _auth_probe(p, remote, branch)
            p.db.set_kv(KV, st)
    else:
        ok = _queue_key(rows) != fs.get("key") or bool(fs.get("tip") and tip and tip != fs["tip"]) \
            or now >= float(fs["told"]) + SAME_FAIL_HOLD_S
    if not ok:
        return (f"held: the last {fs['count']} push batches failed the same way ({str(fs.get('why'))[:200]}); "
                + ("retried once a dry-run push to the remote works" if fs.get("reach") else
                   f"retried when the tip or the approvals change, or {timefmt.short(float(fs['told']) + SAME_FAIL_HOLD_S, p, now)}"))
    fs["told"] = None   # one more try; failing the same way it holds again at once, without another event
    if fs.get("reach"):
        st.pop("backoff_until", None)   # the remote answers: no reason left to wait
    p.db.set_kv(KV, st)
    _event(p.db, None, "push_same_failure_cleared", f"the push queue retries {remote}/{branch} now: "
                                                    f"{'the remote answers again' if fs.get('reach') else 'the tip or the approvals changed or the hold ended'}",
           queued=False)
    return ""


def _queue_state(db) -> dict:
    v = db.kv(KV) or {}
    return v if isinstance(v, dict) else {}


def _event(db, task: dict | None, kind: str, text: str, queued: bool, severity: str = "normal") -> None:
    db.x("INSERT INTO events(ts,source,kind,severity,text,status,task) VALUES(?,?,?,?,?,?,?)",
         (time.time(), f"task:{task['id']}" if task else "daemon", kind, severity, text[:6000],
          "queued" if queued else "handled", task["id"] if task else None))


def torn_key(check: str) -> str:
    """The TORN_ALERT key of one check command."""
    return f"{TORN_ALERT}:{hashlib.sha1(check.encode()).hexdigest()[:12]}"


def setup_key(check: str) -> str:
    """The SETUP_ALERT key of one check command."""
    return f"{SETUP_ALERT}:{hashlib.sha1(check.encode()).hexdigest()[:12]}"


def _torn_text(cmd: str, rec: dict, b: dict, logs) -> str:
    scripts = rec["seen"]
    return (f"Push batches to {b['target']} were held {rec['n']} times in a row because the "
            f"check `{cmd}` failed twice on a transient syntax error in "
            f"{', '.join(scripts) or 'a script'} outside the change: something rewrites "
            f"{'that script' if len(scripts) == 1 else 'those scripts'} in place while the check "
            f"runs. Batches {', '.join(map(str, rec['runs']))} (logs: {logs}/<batch>.log). The "
            f"approvals stay queued and are retried every {syntaxfault.RETRY_S // MIN_S} min; find "
            f"what writes the script and make it rename a temp file into place. This clears "
            f"once that check passes.")


def _setup_text(cmd: str, rec: dict, b: dict, logs) -> str:
    return (f"Push batches to {b['target']} were held {rec['n']} times in a row because the check `{cmd}` "
            f"failed before any test ran, after {setupfault.RERUNS} reruns each: "
            f"{'; '.join(rec['seen']) or 'no fault line kept'}. Batches {', '.join(map(str, rec['runs']))} "
            f"(logs: {logs}/<batch>.log). The approvals stay queued and are retried every "
            f"{setupfault.RETRY_S // MIN_S} min, but this fault keeps coming back: fix the host or test pool the "
            f"check copies to (or the dir it names). Until then its next setup fault on a batch head isolates the "
            f"entry that brings it, and the rest push; one on the tip alone still holds the batch. This clears "
            f"once that check passes or a batch pushes.")


# outcome: (pushq state key, its delivery setting, default, alert key, the hold's detail key, alert text)
_HELD = {"script_torn": ("torn", "push_script_torn_escalate_after", DEFAULT_TORN_AFTER, torn_key, "scripts", _torn_text),
         "setup_fault": ("setup", "push_setup_fault_escalate_after", DEFAULT_SETUP_AFTER, setup_key, "lines",
                         _setup_text)}


def _held_told(p: Project, st: dict, b: dict, m: dict, now: float, outcome: str) -> list[tuple]:
    """Count the batch's `outcome` hold (script_torn: a check failing twice on a transient syntax error outside
    the change; setup_fault: a check that failed before any test ran, after its reruns) per check in its pushq
    state key; the delivery setting's n-th in a row of one check returns its alert, once until it clears. A
    check the batch passed (checks.passed), or a pushed batch, clears its count and so the alert (alerts.holds).
    Another check's hold neither counts nor clears it."""
    key, setting, default, keyer, detail, text = _HELD[outcome]
    checks = m.get("checks") if isinstance(m.get("checks"), dict) else {}
    passed = {str(c) for c in checks.get("passed") or []}
    ended = str(m.get("outcome"))
    counts = {k: v for k, v in (st.get(key) or {}).items()
              if isinstance(v, dict) and ended != "pushed" and k not in passed}
    later = []
    held = checks.get(outcome) if ended == outcome else None
    if isinstance(held, dict) and held.get("check"):
        cmd, prev = str(held["check"]), counts.get(str(held["check"])) or {}
        seen = list(dict.fromkeys([*map(str, held.get(detail) or []), *(prev.get(detail) or [])]))[:10]
        rec = {"key": keyer(cmd), "n": int(prev.get("n") or 0) + 1, "runs": [*(prev.get("runs") or []), b["id"]][-TORN_RUNS:],
               detail: seen, "since": prev.get("since") or now, "alerted": bool(prev.get("alerted"))}
        counts[cmd] = rec
        after = int(_num(_delivery(p).get(setting), default, int, 0))
        if after and rec["n"] >= after and not rec["alerted"]:
            rec["alerted"] = True
            later.append((rec["key"], text(cmd, {**rec, "seen": seen}, b, p.state / "pushes"), "high"))
    if counts:
        st[key] = counts
    else:
        st.pop(key, None)
    return later


def _setup_isolate(db) -> list[str]:
    """The checks whose setup_fault holds raised their push_setup_fault alert (_held_told) and not cleared since:
    the batch (batch.Batch._run_check) treats their next setup fault on a head with entries as that head's
    failed check, so the entry search isolates the entry it follows; on the tip alone, or a pool with no free
    slot, it still holds the batch."""
    return sorted(c for c, rec in (_queue_state(db).get("setup") or {}).items() if isinstance(rec, dict) and rec.get("alerted"))


def _flaky_told(db, st: dict, b, m: dict, now: float) -> None:
    """The marker's flaky_tests (tests that failed and then passed on one rerun at the same head) and
    pre_existing (tests that failed on a rerun on the tip alone too): one queued FLAKY_EVENT each naming the
    ids not reported in the last FLAKY_TOLD_S, so the coordinator queues a fix that makes them deterministic."""
    flaky = [f for f in m.get("flaky_tests") or [] if isinstance(f, dict)]
    told = {k: v for k, v in (st.get("flaky_told") or {}).items() if isinstance(v, (int, float)) and now - v < FLAKY_TOLD_S}
    new = sorted({str(i) for f in flaky for i in f.get("ids") or []} - set(told))
    if new:
        told.update({i: now for i in new})
        heads = sorted({_short_sha(str(f.get("head") or "")) for f in flaky if set(map(str, f.get("ids") or [])) & set(new)})
        _event(db, None, FLAKY_EVENT,
               f"flaky test{'s' if len(new) > 1 else ''} in push batch {b['id']}: {', '.join(new)} failed, then passed on "
               f"one rerun at the same head ({', '.join(heads)}), so the batch went on. Queue a fix that makes "
               f"{'them' if len(new) > 1 else 'it'} deterministic (wait on the real condition or a test clock, not "
               f"wall time).", queued=True)
    pre = [f for f in m.get("pre_existing") or [] if isinstance(f, dict)]
    new = sorted({str(i) for f in pre for i in f.get("ids") or []} - set(told))
    if new:
        told.update({i: now for i in new})
        tips = sorted({_short_sha(str(f.get("tip") or "")) for f in pre if set(map(str, f.get("ids") or [])) & set(new)})
        entries = sorted({str(f.get("entry")) for f in pre if set(map(str, f.get("ids") or [])) & set(new)
                          and f.get("entry") is not None})
        with_ = f"entr{'y' if len(entries) == 1 else 'ies'} {', '.join(entries)}" if entries else "the batch"
        _event(db, None, FLAKY_EVENT,
               f"test{'s' if len(new) > 1 else ''} failing on the push branch itself in push batch {b['id']}: "
               f"{', '.join(new)} failed with {with_} and "
               f"again on a rerun on the tip ({', '.join(tips)}) alone: pre-existing (flaky or already failing), "
               f"so no entry was sent back for {'them' if len(new) > 1 else 'it'}. Queue a fix that makes "
               f"{'them' if len(new) > 1 else 'it'} pass reliably.", queued=True)
    if told or "flaky_told" in st:
        st["flaky_told"] = told


def _dropped_told(db, b, m: dict) -> None:
    """One queued DROPPED_EVENT per commit a batch left out as landed only because the landing resolved a
    conflict in its lines (the results' "dropped_as_resolved": batch._rewritten), for the coordinator to
    check that no work was lost. Once per commit: a later batch that leaves out the same commit again
    (its entry is still queued) tells nobody, so one check is never queued once per batch."""
    for r in m.get("results") or []:
        d = r.get("detail") if isinstance(r, dict) else None
        for x in (d.get("dropped_as_resolved") or []) if isinstance(d, dict) else []:
            if not isinstance(x, dict) or not x.get("commit"):
                continue
            fp = f"{DROPPED_EVENT}:{b['id']}:{x['commit']}"
            end = f":{x['commit']}"   # the same commit told for any batch
            if db.one("SELECT 1 FROM events WHERE kind=? AND substr(fingerprint, -?)=?",
                      (DROPPED_EVENT, len(end), end)):
                continue
            files = ", ".join(map(str, x.get("files") or [])) or "its files"
            db.x("INSERT INTO events(ts,source,kind,fingerprint,severity,text,status) VALUES(?,?,?,?,?,?,?)",
                 (time.time(), "daemon", DROPPED_EVENT, fp, "normal",
                  f"push batch {b['id']} left out commit {_short_sha(str(x['commit']))} of entry #{r.get('id')} "
                  f"(task {r.get('task')}) as landed by {_short_sha(str(x.get('as') or ''))}, which resolved a conflict "
                  f"in its lines of {files}; every line it adds there that the landing lacks pairs with a line the "
                  f"resolution rewrote. Check that the landed copy kept its work; if a line is lost, queue a "
                  f"task that restores it.", "queued"))


def landing_facts(sha: str | None, version: str | None, branch: str | None) -> dict:
    """The landing facts a reply_due event carries: what landed where. Model-free, from records only;
    `landed` is false when no commit or version is on record (nothing landed). Whether the change is
    live is the coordinator's own reply to say."""
    return {"landed": bool(sha or version), "sha": sha, "version": version, "branch": branch}


def _reply(db, task: dict, new: str, text: str, need: str | None = None, facts: dict | None = None) -> None:
    """The answer to the chat that asked for the task, as Daemon._finish_worker gives it: never a post,
    a reply_due event for the coordinator (chatdigest.handoff)."""
    if not task["reply_chat"] or new not in ("done", "failed", "blocked"):
        return
    text = text if new == "done" else f"(task #{task['id']} {new}) {text}"
    wait, reply_wait, error = handback.reply_waits(db, task, need)
    if need and need not in text:
        text += handback.need_line(task["id"], need, reply_wait)
    chatdigest.handoff(db, None, task, new, msgparts.cut(text, f"task #{task['id']}'s hand-off"),
                       facts={**(facts or {}), "need": need, "wait": wait, "wait_error": error is not None})


def post_held(db, ids, tail: str, facts: dict | None = None) -> list[int]:
    """Hand once to the coordinator (chatdigest.handoff raises its reply_due event), with the landing
    `tail`, the chat reply each done task in `ids` held at its hand-off (replymsg.HELD, Daemon
    _hold_reply): its covering review passed and the change was pushed or landed. The held text is
    cleared in the same transaction, so it never posts twice. The ids handed over."""
    out = []
    for i in sorted(ids):
        t = db.task(i)
        if not t or t["status"] != "done" or not t["reply_chat"]:
            continue
        prev = load_result(t["result"])
        held = prev.get(replymsg.HELD) if isinstance(prev, dict) else None
        if not isinstance(held, str):
            continue
        prev.pop(replymsg.HELD)
        with db.tx():
            db.update_task(i, result=dump_result(prev))
            if held.strip():
                chatdigest.handoff(db, None, t, "done", msgparts.cut(f"{held.rstrip()} ({tail})",
                                                                     f"task #{i}'s hand-off"), facts=facts)
                out.append(i)
    return out


def _done_text(prev: dict, summary: str, tail: str) -> str:
    """A landed task's reply: its hand-off's `message` (replymsg) with how it landed, else its summary. A
    chat-provider run's text with no Opus write-up (replymsg.guard) never posts: the coordinator has the hand-off."""
    if replymsg.guard(prev):
        return f"The change landed ({tail}); its hand-off is with the coordinator."
    msg = prev.get(replymsg.FIELD)
    return f"{msg.strip()} ({tail})" if isinstance(msg, str) and msg.strip() else summary


def _short_sha(sha: str | None) -> str:
    return (sha or "?")[:7]


def _batch_reach(db, batch: str | None, b: dict | None = None, m: dict | None = None) -> dict | None:
    """push.reach as batch `batch` recorded it in its marker (`m` when `b` is that batch): whether
    what it pushed is on the branch the work is meant to reach. None when unknown or not asked."""
    if b is not None and m is not None and batch == b["id"]:
        r = m.get("reach")
    else:
        row = db.one("SELECT marker FROM push_batches WHERE id=?", (batch,)) if batch else None
        r = read_dict(Path(row["marker"])).get("reach") if row else None
    return r if isinstance(r, dict) else None


def _landing(row: dict, target: str, reach: dict | None, db) -> str:
    """A pushed or landed row in words: the exact branch and short sha, and whether it is on the
    branch it is meant to reach (push.reach_words), so "pushed" never reads as landed there, and
    whether a push relay's upstream has it yet (relaylag.landing_words)."""
    relay = relaylag.landing_words(db)
    relay = f", {relay}" if relay else ""
    if row["status"] == "pushed":
        return push.landing(row["pushed_sha"], target, reach, row["version"]) + relay
    return f"already on {target} at {_short_sha(row['pushed_sha'])}" + push.reach_words(reach) + relay


def target_line(db, tz: str | None = None) -> str | None:
    """The daily review's line on how far the intended target (delivery.base_ref) is behind the push
    branch, from the reach the last pushed batch recorded in its marker: no git, no model. None when
    no batch recorded a reach (the branches are the same, no marker, or nothing pushed yet)."""
    row = db.one("SELECT id, target, ended, started FROM push_batches WHERE outcome IN ('pushed','landed') "
                 "ORDER BY started DESC LIMIT 1")
    r = _batch_reach(db, row["id"]) if row else None
    if not r or not r.get("ref") or r["ref"] == row["target"]:
        return None
    if tz:   # the project's home zone
        when = timefmt.long(row["ended"] or row["started"], tz)
    else:
        when = time.strftime("%Y-%m-%d %H:%MZ", time.gmtime(row["ended"] or row["started"]))
    if r.get("on") is None:
        return f"Intended target {r['ref']} could not be read at the last push to {row['target']} ({when})"
    n = r.get("behind") if not r.get("on") else 0
    what = (f"is {n} commit{'s' if n != 1 else ''} behind" if isinstance(n, int) and n > 0
            else "is not yet up to date with" if not r.get("on") else "is up to date with")
    return f"Intended target {r['ref']} {what} {row['target']} (as of the last push, {when})"


# approval -----------------------------------------------------------------------------------------
def _commit(p: Project, ref: str) -> str:
    r = _git(p, "rev-parse", "--verify", "--quiet", f"{ref}^{{commit}}")
    return r.stdout.strip() if r.returncode == 0 else ""


def _contains(p: Project, heads: list[str], commit: str) -> bool:
    """Whether `commit` is one of `heads` or an ancestor of one: one git call for all of them."""
    heads = [h for h in heads if h]
    if commit in heads:
        return True
    if not heads:
        return False
    r = _git(p, "rev-list", "-n1", commit, "--not", *heads)
    return r.returncode == 0 and not r.stdout.strip()


def _verdicts(db, review: dict, branches: set[str], now: float) -> tuple[dict[int, int], set[int], dict[int, str]]:
    """Per task with a branch (BRANCH_KINDS), the latest finished review covering it (see _shipped_tasks)
    within INHERIT_WINDOW_S, leaving out `review` itself and the tasks it covers: ({failed task: its
    review}, {passed tasks}, {task: branch})."""
    code = db.q("SELECT id, branch, labels FROM tasks WHERE %s AND branch IS NOT NULL AND branch!=''" % BRANCH_KINDS)
    index = BranchIndex(code)
    own = _shipped_tasks(db, review, [{"branch": b} for b in branches], index)
    reviews = db.q("SELECT * FROM tasks WHERE kind='review' AND status IN ('done','pushing','failed') AND id!=? "
                   "AND updated>=? ORDER BY id DESC", (review["id"], now - INHERIT_WINDOW_S))
    rows: dict[int, list[dict]] = {}
    for r in db.q("SELECT task, branch FROM push_queue WHERE task IN (%s)" % ",".join("?" * len(reviews)),
                  [r["id"] for r in reviews]) if reviews else []:
        rows.setdefault(r["task"], []).append(r)
    failed, passed, seen = {}, set(), set(own)
    for r in reviews:
        for tid in _shipped_tasks(db, r, rows.get(r["id"], []), index) - seen:
            seen.add(tid)
            if r["status"] == "failed":
                failed[tid] = r["id"]
            else:
                passed.add(tid)
    return failed, passed, {t["id"]: t["branch"] for t in code if t["branch"] not in branches}


def _patch_ids(p: Project, shas: list[str]) -> dict[str, str]:
    """{patch-id: commit} of `shas` (git patch-id --stable): equal for a rebased copy of a commit."""
    if not shas:
        return {}
    show = _git(p, "show", "--no-color", "--format=commit %H", "-p", *shas, timeout=INHERIT_GIT_S)
    pid = gitmemo.run(["git", "-C", str(p.root), "patch-id", "--stable"], input=show.stdout, text=True,
                      capture_output=True, timeout=INHERIT_GIT_S)
    return {f[0]: f[1] for f in (line.split() for line in pid.stdout.splitlines()) if len(f) == PATCH_ID_FIELDS}


def _change_id(p: Project, head: str, base: str) -> str:
    """The patch id (git patch-id --stable) of merge-base(head, base)..head as one diff, "" when empty or
    unknown: equal for a rebase of the same change onto a moved base."""
    mb = _git(p, "merge-base", head, base, timeout=INHERIT_GIT_S)
    if mb.returncode != 0 or not mb.stdout.strip():
        return ""
    diff = _git(p, "diff", "--no-color", "--no-ext-diff", mb.stdout.strip(), head, timeout=INHERIT_GIT_S)
    if diff.returncode != 0 or not diff.stdout.strip():
        return ""
    pid = gitmemo.run(["git", "-C", str(p.root), "patch-id", "--stable"], input=diff.stdout, text=True,
                      capture_output=True, timeout=INHERIT_GIT_S)
    return (pid.stdout.split() or [""])[0] if pid.returncode == 0 else ""


def _same_change(p: Project, head: str, reviewed: list[str], tgt: tuple[str, str]) -> bool:
    """Whether `head` carries exactly the change of one of the `reviewed` commits over the target's tip:
    the same patch id (_change_id), as a review's rebase of its reviewed ref onto a moved tip has. Nothing
    looser: a head with any other diff is not a reviewed change."""
    tip = _tracking_tip(p, *tgt) if reviewed else ""
    if not tip:
        return False
    try:
        mine = _change_id(p, head, tip)
        return bool(mine) and any(_change_id(p, r, tip) == mine for r in reviewed)
    except subprocess.TimeoutExpired:
        return False   # git hung: refuse; the review can approve again


def _inherited_commits(p: Project, task: dict, entries: list[dict], tip: str, now: float) -> dict[str, dict[int, list[str]]]:
    """Commits each head adds over the target's `tip` that come from another task whose latest review
    failed: {head: {task id: ["<short sha> <subject>", ...]}}. A commit counts by its hash or by its
    patch-id, so a rebased or cherry-picked copy of a rejected commit is caught too. A rejected
    branch's commits that a passed task's branch also holds are that task's (it was stacked on it).
    Only a rejected task's own work counts as its own: what its starts reach (_fork_bases: the commit it
    started from, its dependencies' branches, its fork point) is not, so a dependent's failed review
    never blocks its prerequisite.
    An entry with `base_of` (a task id) leaves out what that task's fork point (FORK_POINT_REF) holds and
    rebased copies of it: the base it was told to build on, so only what it brought in itself counts.
    Within a gitmemo scope the answer is kept by task, heads and tip: prefetch_git reads it before the
    transaction that judges a hand-off, so its git (`git show -p` among it) never holds the write lock."""
    key = ("pushq.inherited", task["id"], str(task.get("depends_on") or ""),
           tuple((e.get("branch"), e["head"], e.get("base_of")) for e in entries), tip)
    return gitmemo.cached(key, lambda: _read_inherited(p, task, entries, tip, now))


def _fork_bases(p: Project, tid: int, have: set[str], forks: set[str]) -> list[str]:
    """What task `tid`'s own work starts on: the commit it started from (lanewait.START_FROM), the
    branches of the tasks it depends on or started early on (lanewait.EARLY) and its fork point
    (FORK_POINT_REF), where present, also those of the tasks it continues (it carries their start),
    never their own commits. What these reach is never `tid`'s own commits."""
    out, seen, t = [], set(), p.db.task(tid)
    while t and t["id"] not in seen and len(seen) < BASES_WALK_MAX:
        seen.add(t["id"])
        if f"{FORK_POINT_REF}{t['id']}" in forks:
            out.append(f"{FORK_POINT_REF}{t['id']}")
        early = (lanewait.label_value(t, lanewait.EARLY) or "").partition(":")[0]
        for d in dependency_ids(t) + ([int(early)] if early.isdigit() else []):
            if d and d != tid and (dt := p.db.task(d)) and dt.get("branch") in have:
                out.append(dt["branch"])
        sha = lanewait.label_value(t, lanewait.START_FROM) or ""
        if _HEX40.fullmatch(sha) and _git(p, "rev-parse", "--verify", "--quiet", f"{sha}^{{commit}}",
                                          timeout=INHERIT_GIT_S).returncode == 0:
            out.append(sha)
        t = p.db.task(c) if (c := continues_id(t)) else None
    return out


def _read_inherited(p: Project, task: dict, entries: list[dict], tip: str, now: float) -> dict[str, dict[int, list[str]]]:
    failed, passed, branch_of = _verdicts(p.db, task, {e["branch"] for e in entries if e["branch"]}, now)
    have = set(_git(p, "for-each-ref", "--format=%(refname:short)", "refs/heads/",
                    timeout=INHERIT_GIT_S).stdout.split())
    bad = {branch_of[t]: t for t in failed if branch_of.get(t) in have}
    if not bad:
        return {}
    good = [branch_of[t] for t in passed if branch_of.get(t) in have]
    forks = set(_git(p, "for-each-ref", "--format=%(refname)", FORK_POINT_REF.rsplit("/", 1)[0] + "/",
                     timeout=INHERIT_GIT_S).stdout.split())
    by_task: dict[int, set[str]] = {}
    for b, t in bad.items():
        by_task.setdefault(t, set()).update(_git(p, "rev-list", "--no-merges", b, "--not", tip, *good,
                                                 *_fork_bases(p, t, have, forks), timeout=INHERIT_GIT_S).stdout.split())
    rejected = sorted(set().union(*by_task.values()))
    if not rejected:
        return {}
    rejected_set, rejected_ids = set(rejected), _patch_ids(p, rejected)
    out: dict[str, dict[int, list[str]]] = {}
    for e in entries:
        adds = _git(p, "rev-list", "--no-merges", "--right-only", "--cherry-pick", f"{tip}...{e['head']}",
                    timeout=INHERIT_GIT_S).stdout.split()
        start = f"{FORK_POINT_REF}{e['base_of']}" if e.get("base_of") else ""
        base = set(_git(p, "rev-list", "--no-merges", start, "--not", tip, timeout=INHERIT_GIT_S).stdout.split()
                   if start in forks else ())
        base_ids = _patch_ids(p, sorted(base))
        hits = {c: c for c in adds if c in rejected_set and c not in base}
        rest = [c for c in adds if c not in hits and c not in base]
        hits |= {c: rejected_ids[i] for i, c in _patch_ids(p, rest).items() if i in rejected_ids and i not in base_ids}
        for c, src in hits.items():
            subject = _git(p, "log", "-1", "--format=%h %s", c, timeout=INHERIT_GIT_S).stdout.strip()
            for tid in sorted(t for t, own in by_task.items() if src in own):
                out.setdefault(e["head"], {}).setdefault(tid, []).append(subject)
    return out


def head_row(db, head: str) -> dict | None:
    """The push queue's latest row for exactly commit `head` that it holds (OPEN_ROWS) or pushed or landed
    (LANDED_OUTCOMES): its batch runs, or ran and passed, the project's checks on it, so a review precheck
    of that head (daemon.Daemon._precheck) would only repeat them. None for any other head or status
    (conflict, check_failed, refused, requeued, cancelled)."""
    if not head:
        return None
    want = OPEN_ROWS + LANDED_OUTCOMES
    return db.one(f"SELECT id, status, batch FROM push_queue WHERE head=? AND status IN ({','.join('?' * len(want))}) "
                  "ORDER BY id DESC LIMIT 1", (head, *want))


def carried(p: Project, task: dict, head: str, cfg: dict | None = None,
            since_start: bool = False) -> dict[int, list[str]]:
    """What check_approval would refuse in a head the daemon is about to queue a review of: {task id:
    ["<short sha> <subject>", ...]} of the commits `head` carries from other tasks whose latest review
    failed (see _inherited_commits), judged as the auto review of code task `task` will be. `since_start`: only
    those `task` brought in beyond the base it was told to build on (its fork point), not what that base
    already held. {} when the queue is off, the target was never fetched, or git fails or hangs: the
    approval still checks it."""
    tgt = target(p) if enabled(p, cfg) else None
    tip = _tracking_tip(p, *tgt) if tgt else ""
    if not tip or not task.get("branch"):
        return {}
    review = {"id": -1, "parent": None, "title": "", "spec": "", "depends_on": json.dumps([task["id"]]),
              "labels": json.dumps([f"auto_review:{task['id']}"])}
    try:
        entry = {"branch": task["branch"], "head": head}
        found = _inherited_commits(p, review, [entry], tip, time.time()).get(head, {})
        if found and since_start:   # a subset of the full answer: read only when that has any
            found = _inherited_commits(p, review, [{**entry, "base_of": task["id"]}], tip, time.time()).get(head, {})
        return found
    except (subprocess.SubprocessError, OSError):
        return {}


def _approval_entry(e: dict) -> dict:
    """An approval entry as check_approval keeps it."""
    return {"branch": str(e.get("branch") or "").strip()[:200], "head": str(e.get("head") or "").strip().lower()}


def prefetch_git(p: Project, task: dict, result: dict, cfg: dict | None = None) -> None:
    """Within the caller's gitmemo scope, before the transaction that judges `task`'s finished
    hand-off: what _inherited_commits reads from git for it. That is a review's approval (check_approval) or the
    commits a finished code task's head carries (carried, in Daemon._auto_review). Inside the
    transaction the same calls read the memo; one not read here (a moved head or tip) runs as before."""
    if result.get("status") != "done":
        return
    if task.get("kind") == "code":
        head = _commit(p, task["branch"]) if task.get("branch") else ""
        if head:
            carried(p, task, head, cfg, since_start=True)   # the full answer too, read first
        return
    entries = result.get("push")
    d = _delivery(p, cfg)
    if task.get("kind") != "review" or not isinstance(entries, list) or not entries \
            or d.get("push_queue") is not True or not push_allowed(d):
        return
    out = [_approval_entry(e) for e in entries if isinstance(e, dict)]
    tgt = target(p) if enabled(p, cfg) else None
    tip = _tracking_tip(p, *tgt) if tgt else ""
    if not tip or len(out) != len(entries) or not all(_HEX40.fullmatch(e["head"]) for e in out):
        return   # check_approval refuses it before reading _inherited_commits
    try:
        # the refs the review names, as check_approval reads them: a quoted hash is judged by one batched
        # cat-file and rev-lists of the branches it names (worktree._on_heads), history walks that must
        # not run inside the transaction
        fix_branches(p, task, named_refs(p, task))
        for e in out:
            _stray_markers(p, e["head"], tip)
        _inherited_commits(p, task, out, tip, time.time())
    except subprocess.TimeoutExpired:
        pass   # not kept: check_approval reads it again, bounded, as before


def _stray_markers(p: Project, head: str, tip: str) -> list[str]:
    """The conflict markers (conflictfix.stray_markers) a commit adds that `head` carries over `tip`, its
    copies already on `tip` aside. Kept within a gitmemo scope, as _inherited_commits."""
    return gitmemo.cached(("pushq.markers", head, tip), lambda: conflictfix.stray_markers(
        str(p.root), "--cherry-pick", "--right-only", f"{tip}...{head}"))


def _push_conflict(p: Project, task: dict, rows: list[dict]) -> str:
    """The head of the task's latest direct `ttp push` (its marker under state/pushes) when that push
    stopped on a rebase conflict and no push queue row of the task came after it, else ""."""
    last, at = {}, 0.0
    for marker in (p.state / push.DETACHED).glob(f"t{task['id']}-*.json"):
        m = read_dict(marker)
        started = m.get("started") if isinstance(m.get("started"), (int, float)) else 0.0
        if str(m.get("task")) == str(task["id"]) and started >= at:
            last, at = m, started
    head = str(last.get("head") or "")
    if last.get("exit") != push.CONFLICT or not _HEX40.fullmatch(head):
        return ""
    return "" if rows and (rows[-1]["created"] or 0) > at else head


_REF_TOKEN = re.compile(r"[A-Za-z0-9][A-Za-z0-9._/-]{0,199}")
NAMED_MAX = 16   # tokens of a push value tried as commits: a few git reads, bounded


def _named_commits(p: Project, entries: Any) -> list[str]:
    """The commits a review's `push` value names, in whatever form it took (a list of entries, one
    entry, a "branch at sha" string): each 40-hex hash that is a commit here, and each token that
    is a local branch. Free text names none."""
    words: list[str] = []

    def walk(v: Any) -> None:
        if isinstance(v, str):
            words.extend(re.split(r"[\s,;]+", v))
        elif isinstance(v, dict):
            for x in v.values():
                walk(x)
        elif isinstance(v, list):
            for x in v:
                walk(x)
    walk(entries)
    out: list[str] = []
    tries = 0
    for w in dict.fromkeys(w.strip("`'\"()[]<>.:") for w in words):
        if _HEX40.fullmatch(w.lower()):
            ref = w.lower()
        elif "/" in w and _REF_TOKEN.fullmatch(w) and ".." not in w:
            ref = f"refs/heads/{w}"
        else:
            continue
        if (tries := tries + 1) > NAMED_MAX:
            break
        if (sha := _commit(p, ref)) and sha not in out:
            out.append(sha)
    return out


def _all_landed(p: Project, shas: list[str]) -> bool:
    """Whether every commit in `shas` is on the push branch as its tracking ref has it (no fetch): an
    ancestor of its tip, or a commit whose changes the tip already has under another sha (`ttp push`
    rebases, so a review that pushed its head itself names a commit the tip never contains)."""
    tgt = target(p)
    tip = _commit(p, f"refs/remotes/{tgt[0]}/{tgt[1]}") if tgt else ""
    return bool(tip) and all(_contains(p, [tip], s) or _patch_on(p, tip, s) for s in shas)


def _patch_on(p: Project, tip: str, sha: str) -> bool:
    """Every commit `sha` adds over its merge base with `tip` has a patch-equivalent commit on `tip`."""
    try:
        r = _git(p, "rev-list", "--cherry-pick", "--right-only", "--no-merges", f"{tip}...{sha}", timeout=PATCH_GIT_S)
    except (OSError, subprocess.SubprocessError):
        return False
    return r.returncode == 0 and not r.stdout.strip()


def check_approval(p: Project, task: dict, entries: Any, cfg: dict | None = None) -> dict:
    """Validate a review's `push` list with fast local git: {"ignored": why} in a project that does
    not push or, while the queue is off, for a value naming no commit (_named_commits) or only
    commits already on the push branch; {"invalid": why} (also for a value naming another commit, in
    any form, while the queue is off: turned off while the review ran, it runs again and pushes
    itself, as queue_off sends back approvals made before, so no approval is dropped), or {"entries": [{"branch", "head"}], "target": "remote/branch", "added": {head:
    [commit lines]}}. Each head is a full hash of a commit in the project root that the review
    reviewed (worktree.named_refs) or an ancestor of one, or a commit of a fix branch of the lineage
    (worktree.fix_branches: a re-plan that committed on its own branch, not the reviewed one) that
    contains the reviewed branch it builds on. Only the commit the review names is pinned and
    pushed, so a head the reviewer did not name never goes out. A re-approval after a push conflict
    may name any commit, also after the review's own `ttp push` conflicted while the queue was off
    (_push_conflict); the commits it adds over the conflicting head are listed for the event. A
    head that carries commits of another task whose latest review failed (see _inherited_commits) is invalid
    unless its entry lists that task under "inherited": the review judged them; "inherited" then
    names them per head for the event. A task of the review's own lineage (reviewcap.lineage) that an
    earlier valid approval of this same review accepted (JUDGED_KEY) stays accepted: its reviewer
    judged it. A task outside the lineage is never accepted unless listed. A reviewed task whose
    pr_branch (push.pr_elsewhere) the push
    remote has no branch of is a push-branch delivery: "notes" says its label was ignored and why. A
    head with a commit that adds a conflict marker is invalid with its hits under "markers"
    (conflictfix.stray_markers)."""
    d = _delivery(p, cfg)
    if not push_allowed(d):
        return {"ignored": "this project does not allow pushing (delivery.push_allowed)"}
    if push.REVIEW_ONLY_LABEL in task_labels(task):
        return {"ignored": "this review is review only: its change must not reach the push branch"}
    if d.get("push_queue") is not True:
        # An approval in any form (a list, one entry, "branch at sha") is never dropped: the review
        # runs again and pushes the head it approved itself. Free text naming no commit, or commits
        # already on the push branch (a review that pushed itself), is ignored.
        named = _named_commits(p, entries)
        if named and not _all_landed(p, named):
            return {"invalid": "the push queue is off (delivery.push_queue): push with ttp push "
                               "(land the head you approved with `ttp push --detach`, then hand off "
                               "without a push list)"}
        return {"ignored": "the push queue is off (delivery.push_queue)"
                           + ("; what it names is already on the push branch" if named else "")}
    tgt = target(p) if enabled(p, cfg) else None
    bad, notes = _pr_branch_notes(p, task, d, tgt)
    if bad:
        return bad
    if not tgt:
        return {"invalid": "no target branch: set delivery.push_branch"}
    why = _approval_refusal(p, *tgt, push.allow_protected(d))
    if why:
        return {"invalid": why}
    if not isinstance(entries, list) or not entries or not all(isinstance(e, dict) for e in entries):
        return {"invalid": 'list the approved commits as "push": [{"branch": ..., "head": <40-hex sha>}]'}
    bad, out, added, accepted = _entry_verdicts(p, task, entries, _conflicted_heads(p, task), tgt)
    if bad:
        return bad
    tip = _tracking_tip(p, *tgt)
    for e in out if tip else []:
        try:
            hits = _stray_markers(p, e["head"], tip)
        except subprocess.TimeoutExpired:
            hits = []   # git hung: the batch scans the commits again before it carries them
        if hits:
            return {"invalid": f"{_short_sha(e['head'])}: {conflictfix.marker_refusal(hits)}", "markers": hits}
    bad, taken = _inherited_verdict(p, task, out, tip, accepted)
    if bad:
        return bad
    return {"entries": out, "target": f"{tgt[0]}/{tgt[1]}", "added": added,
            **({"inherited": taken} if taken else {}), **({"notes": notes} if notes else {})}


def _pr_branch_notes(p: Project, task: dict, d: dict, tgt: tuple[str, str] | None) -> tuple[dict | None, list[str]]:
    """check_approval's verdict on the tasks the review reviewed: ({"invalid": why}, []) for one a code
    arm handed back or one delivering onto a pr_branch the push remote has, else (None, notes on the
    pr_branch labels ignored because the remote has no such branch)."""
    notes = []
    for t in push._reviewed_tasks(p, str(task["id"])):
        if why := codearm.task_handed_back(p, t["id"]):   # a code arm run that asked for Opus pushes nothing
            return {"invalid": f"#{t['id']}'s latest run handed the task back to Opus (needs_opus: {why}): "
                               f"its head is not approved for the push queue"}, []
        if onto := push.pr_elsewhere(p, t, d):
            if tgt and _absent(p, tgt[0], onto):
                notes.append(f"#{t['id']}'s pr_branch label {onto} was ignored: {tgt[0]} has no such branch"
                             f"{_fork_why(p, tgt[0], onto)}, so the review's approval delivers it to the push branch")
                continue
            return {"invalid": f"#{t['id']} delivers onto its pr_branch {onto}, not the push branch"
                               f"{_fork_why(p, tgt[0], onto) if tgt else ''}: publish it there with "
                               f"`ttp push --own --detach` instead of approving it for the push queue"}, []
    return None, notes


def _conflicted_heads(p: Project, task: dict) -> list[str]:
    """The heads a re-approval by `task` follows up on (any commit may then be approved): its latest
    batch's conflicting rows, else the head a rebase review re-approves, else the head its own
    `ttp push` stopped on."""
    rows = p.db.q("SELECT status, head, created FROM push_queue WHERE task=? ORDER BY id", (task["id"],))
    conflicted = [r["head"] for r in rows if r["created"] == rows[-1]["created"] and r["status"] == "conflict"]
    if not conflicted and (h := rebase_head(task)) and not any(r["status"] in OPEN_ROWS for r in rows):
        # A rebase review (auto_rebase) re-approves the head its predecessor could not land, also once an
        # earlier row of its own was cancelled or sent back (a moved target): none is live or in conflict.
        conflicted = [h]
    if not conflicted and (h := _push_conflict(p, task, rows)):
        conflicted = [h]   # its own `ttp push` (the queue off) stopped on a rebase conflict
    return conflicted


def _entry_verdicts(p: Project, task: dict, entries: list[dict], conflicted: list[str],
                    tgt: tuple[str, str]) -> tuple[dict | None, list[dict], dict, dict]:
    """check_approval's check of each entry's head: ({"invalid": why}, ...) for the first that is no
    full hash of a commit here, or (no re-approval after a conflict) none of the reviewed refs, their
    fix branches nor an ancestor of one; else (None, the entries as kept, {head: commit lines it adds
    over the conflicting heads}, {head: task ids its entry lists as inherited})."""
    reviewed: list[str] | None = None
    built: list[tuple[str, str]] = []
    out, added, accepted = [], {}, {}
    for e in entries:
        head = str(e.get("head") or "").strip().lower()
        if not _HEX40.fullmatch(head):
            return {"invalid": f"head {head[:60] or '(none)'!r} is not a full 40-character commit hash"}, [], {}, {}
        if not _commit(p, head):
            return {"invalid": f"{head} is not a commit in {p.root}"}, [], {}, {}
        if conflicted:
            log = _git(p, "log", "--format=%h %s", "-n", "20", head, "--not", *conflicted)
            added[head] = log.stdout.splitlines() if log.returncode == 0 else []
        else:
            if reviewed is None:
                refs = named_refs(p, task)
                fixes = fix_branches(p, task, refs)
                reviewed = [c for c in (_commit(p, r) for r in refs) if c]
                built = [(tip, on) for tip, on in ((_commit(p, b), _commit(p, r)) for b, r in fixes.items())
                         if tip and on]
                names = ", ".join(refs + list(fixes)) or "none"
            if not _contains(p, reviewed, head) and \
                    not any(_contains(p, [tip], head) and _contains(p, [head], on) for tip, on in built) and \
                    not _same_change(p, head, reviewed, tgt):
                return {"invalid": f"{head} is none of the reviewed refs ({names}) nor an ancestor of one"}, [], {}, {}
        out.append(_approval_entry(e))
        ids = e.get("inherited") if isinstance(e.get("inherited"), list) else []
        accepted[head] = {int(str(i).lstrip("#")) for i in ids if str(i).lstrip("#").isdigit()}
    return None, out, added, accepted


def _inherited_verdict(p: Project, task: dict, out: list[dict], tip: str | None,
                       accepted: dict[str, set[int]]) -> tuple[dict | None, dict[str, list[int]]]:
    """check_approval's check of the commits each head carries from tasks whose latest review failed
    (_inherited_commits): ({"invalid": why}, {}) for a head carrying one its entry does not list and the review's
    lineage did not judge earlier, else (None, {head: the tasks it carries})."""
    try:
        carried = _inherited_commits(p, task, out, tip, time.time()) if tip else {}
    except subprocess.TimeoutExpired:
        carried = {}   # git hung: the push checks still run; the tick must not wait on it
    taken: dict[str, list[int]] = {}
    own: set[int] | None = None
    judged = {int(i) for i in load_result(task.get("result")).get(JUDGED_KEY) or [] if str(i).isdigit()}
    for head, by_task in carried.items():
        left = {t: c for t, c in by_task.items() if t not in accepted[head]}
        if left and own is None:
            own = reviewcap.lineage(p.db, task["id"])
        left = {t: c for t, c in left.items() if not (t in judged and t in own)}
        if left:
            tid, commits = next(iter(left.items()))
            more = f" (and from #{', #'.join(map(str, list(left)[1:]))})" if len(left) > 1 else ""
            mine = sorted(set(left) & own)
            return {"invalid": f"{_short_sha(head)} carries unreviewed commits from #{tid}{more}, whose latest review "
                               f"failed: {'; '.join(commits[:10])}. Approve a head without them, or judge them in "
                               f"this review and, if they are sound, add \"inherited\": {sorted(left)} to its entry"
                               + (f". #{', #'.join(map(str, mine))} {'is' if len(mine) == 1 else 'are'} in this "
                                  f"review's own lineage: if you judged the whole range, listing "
                                  f"{'it' if len(mine) == 1 else 'them'} is the default step" if mine else "")}, {}
        taken[head] = sorted(by_task)
    return None, taken


def _absent(p: Project, remote: str, branch: str, ask: bool | None = None) -> bool:
    """Whether `remote` answers that it has no branch `branch` (one bounded `git ls-remote`), nor has
    the open PR's head repository when that is a fork (_on_fork). An unreachable remote is not an
    answer: False, so the approval is refused as before. Inside a transaction (see _asks) it reads the
    answer prefetch_remote got within ABSENT_TTL_S, else False."""
    key, now = (str(p.root), remote, branch), time.time()
    if not _asks(p, ask):
        hit = _remote_seen.get(key)
        return bool(hit and hit[0] > now and hit[1])
    try:
        ls = _git(p, "ls-remote", "--heads", push.push_side(p.root, remote), f"refs/heads/{branch}",
                  timeout=REFUSAL_TIMEOUT_S)
    except (OSError, subprocess.SubprocessError):
        return False
    if ls.returncode != 0:
        return False
    absent, why = not any(ln.endswith(f"\trefs/heads/{branch}") for ln in ls.stdout.splitlines()), ""
    if absent:
        on, why = _on_fork(p, remote, branch)
        if on is None:
            return False
        absent = not on
    _remote_seen[key] = (now + ABSENT_TTL_S, absent, why)
    return absent


def _on_fork(p: Project, remote: str, branch: str) -> tuple[bool | None, str]:
    """(whether the open PR's head repository has `branch`, why) for a branch `remote` lacks: the fork
    remote `ttp push --own` publishes it to (prhead.claim_remote). False with the reason, so `remote`'s
    answer stands, when the PR is not on a fork, there is none or gh cannot answer; None when the fork
    cannot be read in time (no answer, as an unreachable remote). gh and the fork's `git ls-remote`
    share one REFUSAL_TIMEOUT_S Budget; the fork's default branch is never read."""
    b = pushclaim.Budget(REFUSAL_TIMEOUT_S)
    try:
        fork, why = prhead.claim_remote(p.root, branch, b, remote)
        if not fork:
            return False, why or f"the open PR for {branch} has its head on {remote}'s repository"
        ls = b.call(p.root, "ls-remote", "--heads", fork, f"refs/heads/{branch}", timeout=REFUSAL_TIMEOUT_S)
    except pushclaim.OutOfTime as e:
        return None, f"the open PR's head repository could not be read in time ({e})"
    if ls.returncode != 0:
        return None, f"remote {fork}, the open PR's head repository, could not be read"
    on = any(ln.endswith(f"\trefs/heads/{branch}") for ln in ls.stdout.splitlines())
    return on, f"{why}: {branch} is on remote {fork}" if on else f"{why}: remote {fork} has no {branch} either"


def _fork_why(p: Project, remote: str, branch: str) -> str:
    """What _absent found on the open PR's head repository for `branch`, as " (...)", or ""."""
    hit = _remote_seen.get((str(p.root), remote, branch))
    return f" ({hit[2]})" if hit and len(hit) > 2 and hit[2] else ""


def prefetch_remote(p: Project, task: dict, cfg: dict | None = None) -> None:
    """Asks the remote, before the transaction that finishes `task`'s run opens, what deciding its
    hand-off reads there: the default branch (a review's approval: _approval_refusal) and whether each
    pr_branch label names a branch the remote lacks (check_approval, Daemon._auto_review). Bounded
    and best effort: an unanswered question reads as before, as an unreachable remote."""
    d = _delivery(p, cfg)
    tgt = target(p)
    if not tgt:
        return
    tasks = [task]
    if task.get("kind") == "review":
        if d.get("push_queue") is not True or not push_allowed(d):
            return
        if not push.allow_protected(d):
            _default_branch(p, tgt[0], None, True)
        tasks = push._reviewed_tasks(p, str(task["id"]))
    for t in tasks:
        if onto := push.pr_elsewhere(p, t, d):
            _absent(p, tgt[0], onto, True)


def approve(p: Project, task_id: int, run_id: int | None, approval: dict) -> list[int]:
    """One `approved` row per entry, each pinned at refs/ttp/push/<id>. Call it inside the
    transaction that also moves the task to `pushing`: a failed pin rolls the rows back, and a pin
    without its row is removed by prune_refs."""
    now = time.time()
    ids = []
    for e in approval["entries"]:
        rid = p.db.x("INSERT INTO push_queue(task,run,branch,head,target,status,created,updated) "
                     "VALUES(?,?,?,?,?,'approved',?,?)",
                     (task_id, run_id, e["branch"], e["head"], approval["target"], now, now))
        pin = _git(p, "update-ref", f"{REF_PREFIX}{rid}", e["head"])
        if pin.returncode != 0:
            raise RuntimeError(f"could not pin {e['head']} at {REF_PREFIX}{rid}: {pin.stderr.strip()}")
        ids.append(rid)
    return ids


def queued_text(task: dict, approval: dict) -> str:
    """The feed line of an approval."""
    what = ", ".join(f"{e['branch'] or '?'} at {_short_sha(e['head'])}" for e in approval["entries"])
    text = f"#{task['id']} {task['title']}: approved {what} for {approval['target']}; it goes out with the next batch"
    for note in approval.get("notes") or []:
        text += f"\n{note}"
    for head, ids in (approval.get("inherited") or {}).items():
        text += f"\n{_short_sha(head)} carries commits of #{', #'.join(map(str, ids))}, whose review failed; this review accepted them"
    for head, lines in (approval.get("added") or {}).items():
        text += (f"\nRe-approved after a push conflict; {_short_sha(head)} adds: "
                 + ("; ".join(lines[:20]) if lines else "no new commits"))
    return text


# edges --------------------------------------------------------------------------------------------
def _requeue(db, task: dict, woke: str, extra: dict | None = None) -> None:
    """Run the review again at once and tell its run why (prompts.worker_task shows `woke`)."""
    prev = load_result(task["result"])
    prev.pop(conflictfix.KEY, None)
    db.update_task(task["id"], status="queued", not_before=None, blocked_reason=None,
                   result=dump_result({**prev, "woke": woke[:1500], **(extra or {})}))


def _cancel_rows(db, ids: list[int]) -> None:
    if ids:
        db.x(f"UPDATE push_queue SET status='cancelled', updated=? WHERE status IN ('approved','held') AND id IN "
             f"({','.join('?' * len(ids))})", (time.time(), *ids))


def cancel_orphans(p: Project) -> int:
    """Approved rows of a task that no longer waits for its push are cancelled. The coordinator, the
    web app or `ttp task cancel` moved it (cancelled or queued: expected; anything else is reported).
    Rows already in a batch cannot be withdrawn: the batch reports them."""
    db = p.db
    rows = db.q("SELECT q.id, q.task, t.status FROM push_queue q LEFT JOIN tasks t ON t.id=q.task "
                "WHERE q.status IN ('approved','held') AND (t.status IS NULL OR t.status!='pushing')")
    if not rows:
        return 0
    with db.tx():
        by_task: dict[int, list[dict]] = {}
        for r in rows:
            by_task.setdefault(r["task"], []).append(r)
        for tid, rs in by_task.items():
            _cancel_rows(db, [r["id"] for r in rs])
            task = db.task(tid)
            status = rs[0]["status"] or "gone"
            expected = status in ("cancelled", "queued", "running", "gone")
            _event(db, task, "push_cancelled",
                   f"#{tid}: {len(rs)} approved push{'es' if len(rs) > 1 else ''} withdrawn, since the task is "
                   f"{status}" + ("" if expected else "; requeue it to push again"), queued=not expected)
    return len(rows)


def queue_off(p: Project, cfg: dict | None = None) -> int:
    """With the queue turned off, reviews still waiting on it run again and push themselves."""
    if enabled(p, cfg):
        return 0
    db = p.db
    tasks = db.q("SELECT DISTINCT t.* FROM push_queue q JOIN tasks t ON t.id=q.task "
                 "WHERE q.status IN ('approved','held') AND t.status='pushing'")
    if not tasks:
        return 0
    with db.tx():
        for t in tasks:
            _cancel_rows(db, [r["id"] for r in db.q("SELECT id FROM push_queue WHERE task=? AND status IN ('approved','held')",
                                                (t["id"],))])
            _requeue(db, t, "push queue turned off: push with ttp push")
            _event(db, t, "task_requeued", f"#{t['id']} {t['title']}: the push queue was turned off; its review "
                                           f"runs again and pushes with ttp push", queued=False)
    return len(tasks)


def _target_tip(p: Project, name: str, fetch: bool) -> str | None:
    """The tip of target `name` (remote/branch) as its tracking ref has it, after a bounded fetch when
    asked; None when it cannot be read."""
    remote, _, branch = name.partition("/")
    ref = f"refs/remotes/{remote}/{branch}"
    try:
        if fetch:
            _git(p, "fetch", "-q", remote, f"+refs/heads/{branch}:{ref}", timeout=RECOVER_FETCH_S)
        r = _git(p, "rev-parse", "-q", "--verify", f"{ref}^{{commit}}", timeout=RECOVER_FETCH_S)
    except (OSError, subprocess.SubprocessError):
        return None
    return r.stdout.strip() if r.returncode == 0 and r.stdout.strip() else None


def _follows(p: Project, old: str, name: str) -> bool:
    """Whether target `name`'s tip has target `old`'s tip in it (or both are one commit): an approval
    for `old` stands on `name`, as nothing it was reviewed against is missing there. The old target's
    tip is read from its tracking ref only: it may be the remote that cannot be reached."""
    was, now = _target_tip(p, old, False), _target_tip(p, name, True)
    if not (was and now):
        return False
    try:
        return was == now or _git(p, "merge-base", "--is-ancestor", was, now,
                                  timeout=RECOVER_FETCH_S).returncode == 0
    except (OSError, subprocess.SubprocessError):
        return False


def _same_patch(p: Project, head: str, old: str, name: str) -> bool:
    """Whether `head` carries the same commits, by patch-id, past target `name`'s tip as past target
    `old`'s (both read from their tracking refs, `name` fetched by _follows): the change's own patch
    is unchanged on the new target, so its approval stands there though the targets diverged."""
    was, now = _target_tip(p, old, False), _target_tip(p, name, False)
    if not (was and now and _HEX40.fullmatch(head or "")):
        return False
    try:
        a = _git(p, "merge-base", was, head, timeout=RECOVER_FETCH_S).stdout.strip()
        b = _git(p, "merge-base", now, head, timeout=RECOVER_FETCH_S).stdout.strip()
        mine = reviewreuse._patches(p, a, head) if a and b else []
        return bool(mine) and mine == reviewreuse._patches(p, b, head)
    except Exception:
        return False


def retarget(p: Project, name: str) -> int:
    """Approvals for another target (delivery.push_branch changed). A target change is a delivery
    route, not a code change: where the new target's tip has the old one's in it (or they are one
    commit), the reviewed head is still the reviewed change there, so its approval moves to `name` and
    its review does not run again; the batch runs the push checks on the new tip, where a pass carries
    across by the usual rule. A diverged target where each approved head carries the same commits by
    patch-id past both tips (_same_patch) carries too, recorded as approval_carried on its rows; else
    the review is sent back."""
    db = p.db
    rows = db.q("SELECT q.id, q.task, q.target, q.head FROM push_queue q JOIN tasks t ON t.id=q.task "
                "WHERE q.status IN ('approved','held') AND t.status='pushing' AND q.target!=?", (name,))
    if not rows:
        return 0
    olds = {r["target"]: _follows(p, r["target"], name) for r in rows}    # git before the transaction
    same = {r["id"]: not olds[r["target"]] and _same_patch(p, str(r["head"] or ""), r["target"], name) for r in rows}
    now = time.time()
    with db.tx():
        for tid in dict.fromkeys(r["task"] for r in rows):
            task = db.task(tid)
            old = next(r["target"] for r in rows if r["task"] == tid)
            mine = [r for r in rows if r["task"] == tid]
            if olds[old] or all(same[r["id"]] for r in mine):
                ids = [r["id"] for r in mine]
                db.x(f"UPDATE push_queue SET target=?, updated=? WHERE id IN ({','.join('?' * len(ids))})",
                     (name, now, *ids))
                if olds[old]:
                    why = f"which has {old}'s tip; the reviewed head is unchanged"
                else:
                    why = f"which diverged from {old}, but the change carries the same commits (patch-ids) past both"
                    for r in mine:
                        db.x("UPDATE push_queue SET detail=json_set(CASE WHEN json_valid(detail) THEN detail "
                             "ELSE '{}' END, '$.approval_carried', json(?)) WHERE id=?",
                             (json.dumps({"old_head": r["head"], "new_head": r["head"], "old_target": old,
                                          "target": name, "reason": "same patch-id per commit past both targets"}),
                              r["id"]))
                _event(db, task, "push_retargeted", f"#{tid}: push target changed from {old} to {name}, {why}, "
                                                    f"so its approval moves with it (no review rerun)", queued=False)
                continue
            _cancel_rows(db, [r["id"] for r in db.q("SELECT id FROM push_queue WHERE task=? AND status IN ('approved','held')",
                                                (tid,))])
            woke = f"push target changed: approved for {old}, the target is now {name}"
            _requeue(db, task, woke)
            _event(db, task, "task_requeued", f"#{tid} {task['title']}: {woke}; its review runs again", queued=False)
    return len(rows)


# scheduling ---------------------------------------------------------------------------------------
def _yields(db, r: dict) -> bool:
    return urgent.covers_urgent(db, db.task(r["task"]))


def _approved_rows(db, name: str, now: float | None = None, age_s: float = DEFAULT_AGE_S) -> list[dict]:
    """The approved rows for target `name`, best aged priority first; within it an approval an earlier
    batch sent back as a conflict leads, then by age. A re-approved head would otherwise queue behind
    the newer approvals of its priority, and a peer ahead of it in the batch touching its lines sends
    it back again: each repeat costs another conflict fix and review. Leading, it loses at most to
    what landed before it.
    Aging (`aged_priority`): an approval worse than FAST_PRIORITY sorts one priority better per `age_s`
    (delivery.push_age_s) it has waited since approval, never better than FAST_PRIORITY, so a steady
    stream of priority 1-2 approvals cannot keep it out of batches: priority k joins the priority-2
    lane after (k - 2) * age_s and, older than the stream, leads it. Urgent ones (priority 1 or better)
    stay ahead. Aging over a reserved slot per batch: no batch carries a routine change it does not
    need, and the bound holds whatever the batch size."""
    now = time.time() if now is None else now
    age_s = float(age_s or 0)
    aged = ("CASE WHEN ? > 0 AND t.priority > ? THEN MAX(?, t.priority - CAST(MAX(0, ? - q.created) / ? AS INTEGER)) "
            "ELSE t.priority END")
    return db.q(f"SELECT q.*, t.priority, {aged} AS aged_priority FROM push_queue q JOIN tasks t ON t.id=q.task "
                "WHERE q.status='approved' AND t.status='pushing' AND q.target=? ORDER BY aged_priority, "
                "NOT EXISTS (SELECT 1 FROM push_queue c WHERE c.task=q.task AND c.status='conflict'), q.id",
                (age_s, FAST_PRIORITY, FAST_PRIORITY, now, age_s or 1, name))


def _prio(r: dict) -> int:
    """A row's priority for the batch order: its aged priority (_approved_rows), else its task's (9 if none)."""
    v = r.get("aged_priority", r.get("priority"))
    return int(v if v is not None else NO_PRIORITY)


def _sent_back(db, rows: list[dict]) -> set[int]:
    """The ids of `rows` whose task an earlier batch sent back as a conflict (they lead: _approved_rows)."""
    tasks = {r["task"] for r in rows}
    if not tasks:
        return set()
    back = {r["task"] for r in db.q(f"SELECT DISTINCT task FROM push_queue WHERE status='conflict' "
                                    f"AND task IN ({','.join('?' * len(tasks))})", tuple(tasks))}
    return {r["id"] for r in rows if r["task"] in back}


def dep_waits(p: Project, rows: list[dict], now: float) -> dict[int, dict]:
    """{row id: the sent-back row (of another review) its head is built on} for `rows` that wait
    for that review's landing (DEP_SENT_BACK, DEP_WAIT_S). A git answer it cannot get holds nothing."""
    db = p.db
    sent = db.q("SELECT q.id, q.task, q.branch, q.head FROM push_queue q JOIN tasks t ON t.id=q.task "
                f"WHERE q.status IN ({','.join('?' * len(DEP_SENT_BACK))}) AND q.updated>=? "
                f"AND t.status NOT IN ({','.join('?' * len(TERMINAL_TASK_STATES))}) "
                "AND NOT EXISTS (SELECT 1 FROM push_queue l WHERE l.task=q.task AND l.id>q.id "
                "AND l.status IN ('pushed','landed')) ORDER BY q.id DESC",
                (*DEP_SENT_BACK, now - DEP_WAIT_S, *TERMINAL_TASK_STATES)) if rows else []
    out: dict[int, dict] = {}
    for s in sent:
        reworks = [o["head"] for o in db.q(
            f"SELECT head FROM push_queue WHERE task=? AND id>? AND status IN ({','.join('?' * len(OPEN_ROWS))})",
            (s["task"], s["id"], *OPEN_ROWS))]
        if any(h == s["head"] or _ancestor(p, s["head"], h) for h in reworks):
            continue   # its open approval still carries the old head: stacked in one batch as usual
        for r in rows:
            if r["id"] not in out and r["task"] != s["task"] and r["branch"] != s["branch"] \
                    and r["head"] != s["head"] and _ancestor(p, s["head"], r["head"]):   # never its own lineage
                out[r["id"]] = s
    return out


def _remember_tip_head(kind: str, tip: str, head: str, value: Any) -> Any:
    """Keep `value` as git's answer of `kind` about tip..head in _tip_head_seen (commits never change),
    starting over once it holds MEMO_MAX answers; returns `value`."""
    if len(_tip_head_seen) > MEMO_MAX:
        _tip_head_seen.clear()
    _tip_head_seen[(kind, tip, head)] = value
    return value


def _tip_idents(p: Project, tip: str, head: str) -> dict | None:
    """{(author name, email, author date): [(sha, committer time, files, patch-id), ...]} of tip..head's
    commits (merges aside), cached; None when git cannot tell in STACK_GIT_S. A rebase, amend or reword
    keeps a commit's author ident and moves its committer time (batch._rewritten matches commits the same
    way); one author may make several commits within one second, so an ident alone never names one."""
    if ("idents", tip, head) in _tip_head_seen:
        return _tip_head_seen[("idents", tip, head)]
    try:
        r = _git(p, "log", "--no-merges", "--name-only", "--date=raw",
                 "--format=%x00%H%x00%an%x00%ae%x00%ad%x00%ct", f"{tip}..{head}", "--", timeout=STACK_GIT_S)
        patches = _git(p, "log", "-p", "--no-merges", "--no-color", "--no-ext-diff", "--format=commit %H",
                       f"{tip}..{head}", "--", timeout=STACK_GIT_S) if r.returncode == 0 else r
        pid = gitmemo.run(["git", "-C", str(p.root), "patch-id", "--stable"], input=patches.stdout, text=True,
                          capture_output=True, timeout=STACK_GIT_S) if patches.returncode == 0 else patches
    except (OSError, subprocess.SubprocessError):
        return None
    if pid.returncode != 0:
        return None
    pids = {f[1]: f[0] for f in (ln.split() for ln in pid.stdout.splitlines()) if len(f) == PATCH_ID_FIELDS}
    out: dict = {}
    parts = r.stdout.split("\0")[1:]
    last = IDENT_FIELDS - 1   # the committer time, with the files after it
    for k in range(0, len(parts) - last, IDENT_FIELDS):
        sha, name, email, date = parts[k:k + last]
        ct, _, files = parts[k + last].partition("\n")
        if ct.isdigit():
            out.setdefault((name, email, date), []).append(
                (sha, int(ct), frozenset(x for x in files.split("\n") if x), pids.get(sha, "")))
    return _remember_tip_head("idents", tip, head, out)


def overlap_waits(p: Project, rows: list[dict], now: float, tip: str) -> tuple[dict[int, dict], dict[int, int]]:
    """Approvals whose own commits overlap another open change's: (waits, before). An approval
    carrying an older copy of a commit (same author ident and files, older committer time, another
    patch-id) that another open review's head or code task's branch holds a newer rewrite of would
    conflict with that change's landing and lose its approval each time it lands; a same-patch copy (a
    plain rebase or cherry-pick) cannot, so it holds nothing. If the other is approved too (in `rows`), it
    goes first: before = {row id: that row's id}, and the later one is rebased once onto it. Else
    waits = {row id: {"task", "head", "why"}} until it lands (its commits are then on the tip), it
    ends, or DEP_WAIT_S has passed since the approval. A git answer it cannot get holds nothing."""
    if not rows or not tip:
        return {}, {}
    db = p.db
    terminal = ",".join("?" * len(TERMINAL_TASK_STATES))
    others: dict[str, dict] = {}   # branch: {"task", "head", "row"}
    try:
        refs = _git(p, "for-each-ref", "--format=%(refname:short)%00%(objectname)", "refs/heads",
                    timeout=STACK_GIT_S).stdout
    except (OSError, subprocess.SubprocessError):
        refs = ""
    heads = dict(ln.split("\0", 1) for ln in refs.splitlines() if "\0" in ln)
    for t in db.q(f"SELECT id, branch FROM tasks WHERE COALESCE(branch, '')!='' AND {OPEN_TASKS} ORDER BY id"):
        if t["branch"] in heads:
            others.setdefault(t["branch"], {"task": t["id"], "head": heads[t["branch"]], "row": None})
    for q in db.q(f"SELECT q.id, q.task, q.branch, q.head FROM push_queue q JOIN tasks t ON t.id=q.task "
                  f"WHERE q.status IN ({','.join('?' * len(OPEN_ROWS))}) AND t.status NOT IN ({terminal}) "
                  "ORDER BY q.id", (*OPEN_ROWS, *TERMINAL_TASK_STATES)):
        others[q["branch"]] = {"task": q["task"], "head": q["head"], "row": None}
    for r in rows:
        others[r["branch"]] = {"task": r["task"], "head": r["head"], "row": r["id"]}
    waits: dict[int, dict] = {}
    before: dict[int, int] = {}
    for r in rows:
        mine = _tip_idents(p, tip, r["head"]) or {}
        for branch, o in others.items() if mine else ():
            if branch == r["branch"] or o["task"] == r["task"] or o["head"] == r["head"]:
                continue
            theirs = _tip_idents(p, tip, o["head"]) or {}
            stale = [sha for k, cs in mine.items() for sha, ct, files, pid in cs
                     if any(o_sha != sha and o_ct > ct and o_files == files and o_pid != pid
                            for o_sha, o_ct, o_files, o_pid in theirs.get(k, ()))]
            if not stale:
                continue
            if o["row"] is not None:
                before.setdefault(r["id"], o["row"])
            elif now - float(r["created"]) < DEP_WAIT_S and r["id"] not in waits:
                waits[r["id"]] = {"task": o["task"], "head": o["head"], "why": (
                    f"review #{r['task']}'s approval waits for #{o['task']} to land {branch} "
                    f"({_short_sha(o['head'])}): it carries an older copy of {len(stale)} commit"
                    f"{'s' if len(stale) != 1 else ''} that change has since rewritten, so it is rebased onto "
                    f"that landing once")}
    return waits, before


def _landing_order(rows: list[dict], before: dict[int, int], approved: set[int]) -> list[dict]:
    """`rows` with each row that another must follow (overlap_waits' before) placed ahead of it; a row
    whose predecessor is approved but not among `rows` waits for a batch that takes both."""
    by = {r["id"]: r for r in rows}
    out: list[dict] = []
    seen: set = set()

    def put(r: dict) -> None:
        if r["id"] in seen:
            return
        seen.add(r["id"])
        if (b := before.get(r["id"])) in by:
            put(by[b])
        elif b in approved:
            return
        out.append(r)
    for r in rows:
        put(r)
    return out


def _tracking_tip(p: Project, remote: str, branch: str) -> str:
    """The target's tip as last fetched: no network in the tick."""
    return _commit(p, f"refs/remotes/{remote}/{branch}")


def _gap_for(d: dict, last: dict | None) -> tuple[float, str]:
    """The gap after the last batch and the delivery key that set it: delivery.push_min_gap_s, or at most
    delivery.push_env_gap_s when it ended env_fault — only the check-runner fault batch.py records with
    envfault.record(queue=True), which envfault.held keeps the queue off for while it is open, so the gap
    only has to cover its probe. A push that failed for want of a login records no fault (its own outcome,
    "no_login"): nothing holds the queue for it, so it keeps push_min_gap_s."""
    gap = _num(d.get("push_min_gap_s"), DEFAULT_MIN_GAP_S, float, 0)
    if last and last["outcome"] == "env_fault":
        env = _num(d.get("push_env_gap_s"), DEFAULT_ENV_GAP_S, float, 0)
        if env < gap:
            return env, "push_env_gap_s"
    return gap, "push_min_gap_s"


def _gap_left(db, now: float, gap: float) -> float:
    """Seconds until delivery.push_min_gap_s has passed since the last batch ended, from the end it
    recorded in push_batches (a dead batch's is when finalize found it), so a restart or a failed batch
    never stretches the wait. An end in the future (the clock went back) counts as passed."""
    if gap <= 0:
        return 0.0
    last = db.one("SELECT MAX(COALESCE(ended, finalized, started)) AS t FROM push_batches")
    t = float(last["t"]) if last and last["t"] is not None else None
    return 0.0 if t is None or t > now else max(0.0, t + gap - now)


def _tip_fix(p: Project, rows: list[dict], bad: dict) -> dict | None:
    """The first of `rows` (approved, not yet tried on the failing tip of `bad`, state "bad_tip") that
    fixes that tip: its change touches the test files the tip fails (bad["ids"]), or its review's or
    the reviewed task's spec or hand-off says it fixes the tip or the failing tests (TIP_FIX_RE) and
    also names this tip (its sha) or one of its failing tests (an id, its file or its test name): fix
    words alone match routine specs. due pushes it alone first, so the others are not bisected
    against a tip that fails on its own."""
    ids = [str(i) for i in bad.get("ids") or []]
    files = {i.split("::")[0] for i in ids if i.split("::")[0].endswith(".py")}
    names = {n for i in ids if "::" in i and len(n := i.rsplit("::", 1)[1].split("[")[0]) >= TEST_NAME_MIN}
    tip = str(bad.get("tip") or "").lower()

    def names_tip(x: str) -> bool:
        if tip and any(tip.startswith(h.lower()) for h in re.findall(r"\b[0-9a-fA-F]{7,40}\b", x)):
            return True
        return any(w in x for w in (*ids, *files)) or any(re.search(rf"\b{re.escape(n)}\b", x) for n in names)

    for r in rows:
        if files and (got := _changed_files(p, bad["tip"], r["head"])) and files & got:
            return r
        t = p.db.task(r["task"]) or {}
        texts = [str(t.get("title") or ""), str(t.get("spec") or "")]
        for dep in t.get("depends_on") or [] if isinstance(t.get("depends_on"), list) else []:
            if (d := p.db.task(dep)) is not None:
                texts += [str(d.get("title") or ""), str(d.get("spec") or "")[:4000], str(d.get("result") or "")[:4000]]
        if any(TIP_FIX_RE.search(x) for x in texts) and any(names_tip(x) for x in texts):
            return r
    return None


def _urgent_waits(p: Project, live: str, now: float) -> None:
    """One push_urgent_waiting event to the coordinator per urgent approval (urgent.covers_urgent, or
    priority 1) that waited URGENT_WAIT_S behind the running batch `live`; DB reads only."""
    db = p.db
    rows = db.q("SELECT id, task, created FROM push_queue WHERE status='approved' AND created<=?",
                (now - URGENT_WAIT_S,))
    st = _queue_state(db)
    told = [i for i in st.get("urgent_told") or [] if i in {r["id"] for r in rows}]
    new = []
    for r in rows:
        if r["id"] in told:
            continue
        t = db.task(r["task"])
        if t and (urgent.covers_urgent(db, t) or int(t.get("priority") or DEFAULT_PRIORITY) <= 1):
            new.append(r)
    if not new and told == (st.get("urgent_told") or []):
        return
    st["urgent_told"] = told + [r["id"] for r in new]
    db.set_kv(KV, st)
    for r in new:
        _event(db, db.task(r["task"]), "push_urgent_waiting",
               f"urgent approval of review #{r['task']} has waited {(now - float(r['created'])) / MIN_S:.0f} min "
               f"behind the running push batch {live}: stop that batch or push this one alone if it cannot wait",
               queued=True, severity="high")


def due(p: Project, now: float | None = None, cfg: dict | None = None, lock: bool = True) -> tuple[list[dict], str]:
    """The approved rows a batch (a push train) should take now and why; or ([], why not). A train takes
    every approval due at its start, best priority first: delivery.push_batch_max only starts one at
    once (kept for compatibility), it caps nothing, so the full push checks run once for all of them. Only local state is read: no fetch, no checks (an open runner
    fault, envfault, is probed again at most once a minute and holds every batch). No batch starts
    while the last one's push phase still runs; its after_push (the deploy) does not hold the next one,
    which merges and checks meanwhile (deploys still run one at a time: batch._deploy). After a clean batch an approval
    starts one at once unless a review is running or ready, which it waits for at most
    delivery.push_batch_s. After a batch that did not end clean (a failing tip, a dead batch), unless
    the batch is full or holds one the last batch requeued untested, it waits for
    delivery.push_min_gap_s since the last one. Approvals that waited while the last batch ran, clean
    or not, start the next one as soon as it ends (not the ones it held itself). Fast approvals
    (fast_ids: urgent, priority 1-2 or aged to it (delivery.push_age_s: _approved_rows), or sharing no file
    with an earlier unlanded approval) wait for neither: they start a train at once and lead it, and
    every other approval rides in it. After a batch a
    reboot cut short its members still approved go again at once, alone and in its order (_cut_members).
    A push holding its turn blocks all of this ("another push holds its turn"), unless `lock` is False
    (schedule asks so, to reserve the next turn for the batch: reserve_turn). While the turn is
    reserved, detached pushes that only wait for it (their run locks) no longer block."""
    now = time.time() if now is None else now
    if not enabled(p, cfg):
        return [], "the push queue is off"
    tgt = target(p)
    if not tgt:
        return [], "no push target (delivery.push_branch)"
    remote, branch = tgt
    db = p.db
    live = db.one("SELECT id FROM push_batches WHERE finalized IS NULL ORDER BY started LIMIT 1")
    if live:
        _urgent_waits(p, live["id"], now)
        return [], f"batch {live['id']} is still going"
    d = _delivery(p, cfg)
    rows = _approved_rows(db, f"{remote}/{branch}", now, _num(d.get("push_age_s"), DEFAULT_AGE_S, float, 0))
    if not rows:
        return [], "nothing approved"
    rows, before, waits = _free_of_waits(p, rows, now, _tracking_tip(p, remote, branch))
    if not rows:
        return [], waits
    approved = {r["id"] for r in rows}
    st = _queue_state(db)
    if held := _start_held(p, st, remote, branch, rows, now, lock):
        return [], held
    picked, rows, tried = _bad_tip_order(p, st, remote, branch, rows, now, _bad_tip_retry_s(d))
    if picked:
        return picked
    last = db.one("SELECT id, outcome, COALESCE(after_finalized, finalized, ended, started) AS freed "
                  "FROM push_batches ORDER BY started DESC LIMIT 1")
    # Approvals the last batch requeued after a blamed entry without checking them: no gap, as it
    # spent its checks on the others (batch._close marks them "untested").
    untested = [r for r in rows if last and r["batch"] == last["id"] and _detail(r).get("untested")]
    yielded = [r for r in rows if last and r["batch"] == last["id"] and _detail(r).get("yielded")]
    if yielded and (hot := [r for r in rows if r["id"] not in tried and r["batch"] != last["id"] and _yields(db, r)]):
        # The last batch stopped its search for these (batch.Batch._yield_now): they go alone, before
        # the approvals it requeued, so no routine one's failure costs them a bisect again. Its own
        # entries never count here, urgent or not: taking them again would only restart its search.
        return hot, (f"{len(hot)} urgent or priority-1 approval{'s' if len(hot) != 1 else ''} that "
                           f"{last['id']} stopped its search for; its {len(yielded)} requeued approval"
                           f"{'s' if len(yielded) != 1 else ''} go next")
    if last and last["outcome"] == "rebooted" and (cut := _cut_members(db, last, rows)):
        return cut
    fast = fast_ids(p, rows, _tracking_tip(p, remote, branch), skip=tried)
    why, wait = _start_why(db, d, rows, last, untested, yielded, now)
    if wait and not fast:
        return [], wait
    if wait:
        why = _fast_lead_why(db, rows, fast)
    rows = [r for r in rows if r["id"] in fast] + [r for r in rows if r["id"] not in fast]   # they lead
    if before:   # overlapping approvals: the one holding the newer commits goes first (overlap_waits)
        rows = _landing_order(rows, before, approved)
        if not rows:
            return [], "overlapping approvals wait for a batch that takes them in order"
    tip = _tracking_tip(p, remote, branch)
    solo = _solo_paths(d)   # aging lets a routine approval lead, never skip the one-per-batch hold
    taken, held = _one_solo(p, rows, len(rows), solo, tip, fast_ids(p, rows, tip, skip=tried, aged=False) if solo else fast)
    if held:
        why += (f"; {len(held)} more approval{'s' if len(held) != 1 else ''} touching delivery.push_solo_paths "
                f"wait{'s' if len(held) == 1 else ''} for a later batch (one per batch)")
    return taken, why


def _free_of_waits(p: Project, rows: list[dict], now: float, tip: str) -> tuple[list[dict], dict, str]:
    """due's approvals without those waiting on another review's landing (dep_waits) or on an
    overlapping earlier one (overlap_waits): (the rest, overlap_waits' order, why every one waits)."""
    deps = dep_waits(p, rows, now)
    laps, before = overlap_waits(p, [r for r in rows if r["id"] not in deps], now, tip)
    if not (deps := {**laps, **deps}):
        return rows, before, ""
    waiting, rows = [r for r in rows if r["id"] in deps], [r for r in rows if r["id"] not in deps]
    return rows, before, "; ".join(deps[r["id"]].get("why") or (
        f"review #{r['task']}'s approval waits for review #{deps[r['id']]['task']} to "
        f"land its sent-back head {_short_sha(deps[r['id']]['head'])}, which it is built on") for r in waiting)


def _fast_lead_why(db, rows: list[dict], fast) -> str:
    """Why the fast approvals start a train now. Independent, urgent or priority 1-2 approvals start one
    at once (no window, no gap); every other approval rides in it, so the full checks run once for all
    (a failing one leaves the train by its failing tests alone)."""
    lead = [r for r in rows if r["id"] in fast]
    hot = sum(1 for r in lead if urgent.covers_urgent(db, db.task(r["task"])))
    why = (f"{len(lead)} approval{'s' if len(lead) != 1 else ''} that "
           f"{'is' if len(lead) == 1 else 'are'} urgent, priority 1-{FAST_PRIORITY} or share no file with an "
           f"earlier unlanded one" + (f" ({hot} an urgent review)" if hot else ""))
    if len(rows) > len(lead):
        why += f"; {len(rows) - len(lead)} more ride in the train"
    return why


def _start_held(p: Project, st: dict, remote: str, branch: str, rows: list[dict], now: float,
                lock: bool) -> str | None:
    """Why due starts no batch for approvals that are due (a pause, a same-failure hold, a backoff, a
    runner fault, another push's turn), or None."""
    paused = p.db.paused_resources()
    if push.lock_name(remote, branch) in paused or "push" in paused:
        return "the push resource is paused"
    if held := _same_held(p, st, remote, branch, rows, _tracking_tip(p, remote, branch), now):
        return held
    if float(st.get("backoff_until") or 0) > now and not _auth_back(p, st, remote, branch, now):
        why = " (the last push was rejected for authentication: it retries once push access works)" \
            if st.get("auth_wait") else ""
        return f"backing off until {timefmt.short(float(st['backoff_until']), p, now)}{why}"
    if held := envfault.held(p, now):   # a check runner the host lacks: checks would only fail on it
        return held
    # A detached push that only queues for the turn does not hold it (push.busy_locks): the batch queues
    # behind it in arrival order; while the batch's turn is reserved, run locks do not hold it back.
    if lock and (not locks.any_free(push.lock_paths(p, remote, branch)) or (
            not turn_reserved(p, now) and push.busy_locks(p))):
        return LOCK_WHY
    return None


def _bad_tip_order(p: Project, st: dict, remote: str, branch: str, rows: list[dict], now: float,
                   retry_s: float) -> tuple[tuple[list[dict], str] | None, list[dict], set]:
    """due's order on a known-bad tip: (due's answer, rows, tried) when an approval fixes the tip, changes
    only tests (it may fix a flaky one; unless a fast one starts a train at once) or every one was tried
    on it, held until _bad_until; else (None, the approvals not tried on it first, the ids tried on it)."""
    bad = st.get("bad_tip") or {}
    if not (bad.get("tip") and _tracking_tip(p, remote, branch) == bad["tip"]):
        return None, rows, set()
    # Approvals not yet tried on the failing tip go first: one of them may fix it. With none, the
    # tried ones wait, so the same tip is not checked again and again.
    tried = set(bad.get("tried") or [])
    fresh = [r for r in rows if r["id"] not in tried]
    if fix := _tip_fix(p, fresh, bad):
        return ([{**fix, "tip_fix": True}], (f"approval #{fix['id']} (review #{fix['task']}) fixes the failing tip {_short_sha(bad['tip'])}: "
                f"it goes alone first, then the rest rebuild on the new tip")), rows, tried
    if not fast_ids(p, fresh, bad["tip"]) and (fix := next((r for r in fresh if _tests_only(p, bad["tip"], r["head"])),
                                                            None)):
        return ([{**fix, "tip_fix": True}], (f"approval #{fix['id']} (review #{fix['task']}) changes only tests and "
                f"may fix the failing tip {_short_sha(bad['tip'])}: it goes alone at once, then the rest rebuild "
                f"on the new tip")), rows, tried
    if not fresh and now < (until := _bad_until(bad, retry_s)):
        return ([], (f"held: the tip {_short_sha(bad['tip'])} fails its checks on its own and every approval was "
                     f"tried on it; next try {timefmt.short(until, p, now)} unless the tip or the approvals change")), rows, tried
    return None, fresh + [r for r in rows if r["id"] in tried], tried


def _start_why(db, d: dict, rows: list[dict], last: dict | None, untested: list[dict], yielded: list[dict],
               now: float) -> tuple[str, str]:
    """(why due starts a batch now, "") or ("", what it waits for) by the batch window, the gap after a
    batch that did not end clean and the approvals the last batch left (fast ones aside)."""
    window = _num(d.get("push_batch_s"), DEFAULT_BATCH_S, float, 0)
    cap = int(_num(d.get("push_batch_max"), DEFAULT_BATCH_MAX, int, 1))   # starts a train; caps none
    gap, _ = _gap_for(d, last)
    clean = not last or last["outcome"] in CLEAN_OUTCOMES
    why = wait = ""
    if last and last["outcome"] == "rebooted":   # none of its members is still approved
        why = f"a rerun of {last['id']}, cut short by a reboot"
    elif len(rows) >= cap:
        why = f"{len(rows)} approvals"
    elif untested:
        why = f"{len(untested)} approval{'s' if len(untested) != 1 else ''} {last['id']} requeued untested"
    elif yielded:   # the urgent ones it stopped for were withdrawn: the search goes on at once
        why = f"{len(yielded)} approval{'s' if len(yielded) != 1 else ''} {last['id']} requeued for an urgent one"
    elif last and (n := sum(1 for r in rows if r["batch"] != last["id"]
                            and float(r["created"]) <= float(last["freed"] or 0))):
        # Approved while the last train ran: the next one starts as it ends, clean or not.
        why = f"{n} approval{'s' if n != 1 else ''} waited out {last['id']}"
    elif not clean and (left := _gap_left(db, now, gap)) > 0:
        wait = f"{left:.0f} s left of the {gap:.0f} s gap since the last batch ended"
    elif now - min(r["created"] for r in rows) >= window:
        why = f"the oldest approval waited {window:.0f} s"
    elif not db.one("SELECT id FROM tasks WHERE kind='review' AND status='running' LIMIT 1") and not any(
            t["kind"] == "review" for t in db.ready_tasks()):
        why = "no review is running or ready"
    else:
        wait = "waiting for more approvals"
    return why, wait


def _marker_ids(marker) -> list[int]:
    """The entry ids of a batch marker, in its order."""
    return [e["id"] for e in (read_dict(Path(marker)).get("entries") or []) if isinstance(e, dict)
            and isinstance(e.get("id"), int)] if marker else []


def _cut_members(db, last: dict, rows: list[dict]) -> tuple[list[dict], str] | None:
    """The rerun of `last`, a batch a reboot cut short: its members still approved, in its order, and why.
    The same entries on the same tip make the same merged tree, so the passes and per-file resumes it
    recorded there (pushpass) count and only its unfinished steps run; on a moved tip verdictcarry
    decides. A withdrawn, cancelled or held member is not in `rows` and stays out; approvals that came
    after it wait for the next batch. None when no member is left."""
    b = db.one("SELECT marker FROM push_batches WHERE id=?", (last["id"],))
    mine = {r["id"]: r for r in rows if r["batch"] == last["id"]}
    order = _marker_ids(b["marker"] if b else None)
    kept = [mine[i] for i in order if i in mine] + [r for i, r in mine.items() if i not in order]
    if not kept:
        return None
    n, gone, later = len(kept), len([i for i in order if i not in mine]), len(rows) - len(kept)
    why = (f"a rerun of {last['id']}, cut short by a reboot: its {n} approval{'s' if n != 1 else ''} again, "
           f"resuming from its finished steps")
    if gone:
        why += f"; {gone} no longer approved (withdrawn, cancelled or held) left out"
    if later:
        why += f"; {later} newer approval{'s' if later != 1 else ''} wait{'s' if later == 1 else ''} for the next batch"
    return kept, why


def _changed_files(p: Project, tip: str, head: str) -> frozenset | None:
    """The files `head` changes over its merge base with `tip` (`git diff tip...head`), cached per
    (tip, head); None when git cannot tell."""
    if ("files", tip, head) in _tip_head_seen:
        return _tip_head_seen[("files", tip, head)]
    try:
        r = _git(p, "diff", "--name-only", "--no-renames", f"{tip}...{head}", timeout=INHERIT_GIT_S)
    except (OSError, subprocess.SubprocessError):
        return None
    return _remember_tip_head("files", tip, head, frozenset(r.stdout.split("\n")) - {""} if r.returncode == 0 else None)


def fast_ids(p: Project, rows: list[dict], tip: str, skip: set = frozenset(), aged: bool = True) -> set[int]:
    """The ids of `rows` (approved, same target) that go in a batch of their own at once: urgent
    (urgent.covers_urgent), of priority FAST_PRIORITY or better (aged: _approved_rows), or changing no file that an earlier
    row still in the queue (approved, batched or held) changes. Files overlap.ignore lists
    (changesets, changelogs, manifests) do not count. A row sent back as a conflict counts as earlier
    than every routine row of its priority or worse (it leads them: _approved_rows), so an older peer sharing
    its files never goes ahead of it. A row git cannot read is not independent, nor is any with no
    fetched tip; rows in `skip` (already tried on a failing tip) are never fast. `aged` False: by the
    task's own priority, not the aged one (the push_solo_paths hold: _one_solo)."""
    if not rows:
        return set()
    db = p.db
    out = {r["id"] for r in rows if r["id"] not in skip and (
        (_prio(r) if aged else _prio({"priority": r.get("priority")})) <= FAST_PRIORITY
        or urgent.covers_urgent(db, db.task(r["task"])))}
    if not tip:
        return out
    globs = overlap.settings(p).get("ignore")
    earlier = db.q(f"SELECT id, head FROM push_queue WHERE status IN ({','.join('?' * len(OPEN_ROWS))}) "
                   f"AND target=? AND id<=? ORDER BY id", (*OPEN_ROWS, rows[0]["target"], max(r["id"] for r in rows)))
    files: dict[int, frozenset | None] = {}
    for e in earlier:
        got = _changed_files(p, tip, e["head"]) if e["head"] else None
        files[e["id"]] = None if got is None else frozenset(f for f in got if not overlap._ignored(f, globs))
    back = _sent_back(db, rows)
    prio = {r["id"]: _prio(r) for r in rows}
    for r in rows:
        mine = files.get(r["id"])
        if r["id"] in skip or r["id"] in out or not mine:
            continue
        ahead = {b for b in back if b != r["id"] and prio[b] <= prio[r["id"]]}
        if all(files.get(e["id"]) is not None and not (mine & files[e["id"]])
               for e in earlier if e["id"] < r["id"] or e["id"] in ahead):
            out.add(r["id"])
    return out


def _solo_paths(d: dict) -> list[str]:
    v = d.get("push_solo_paths", SOLO_PATHS)
    v = [v] if isinstance(v, str) else v if isinstance(v, (list, tuple)) else []
    return [str(x) for x in v if str(x).strip()]


def _one_solo(p: Project, rows: list[dict], cap: int, paths: list[str], tip: str,
              fast: set = frozenset()) -> tuple[list[dict], list[dict]]:
    """Up to `cap` of `rows` in order, at most one routine one (not in `fast`) a change touching `paths`
    since it left `tip`: (taken, the touching ones left for a later batch). The oldest touching one
    (one sent back as a conflict before any other: _approved_rows) leads the routine part, so each waits at most one batch per older one, never behind newer ones of
    a better priority. Fast rows (by their own priority: due) are never held and lead. A row git cannot tell about counts as touching (one
    per batch is the safe side)."""
    if not paths or len(rows) < 2:
        return rows[:cap], []
    touching = [r for r in rows if r["id"] not in fast and _touches_paths(p, tip, f"{REF_PREFIX}{r['id']}", paths)]
    if not touching:
        return rows[:cap], []
    back = _sent_back(p.db, touching)
    lead = min(touching, key=lambda r: (r["id"] not in back, r["id"]))
    held = [r for r in touching if r is not lead]
    first = [r for r in rows if r["id"] in fast]
    order = first + [lead] + [r for r in rows if r["id"] not in fast and r is not lead and r not in held]
    return order[:cap], held


def _touches_paths(p: Project, tip: str, ref: str, paths: list[str]) -> bool:
    if not tip:
        return True
    try:
        r = _git(p, "diff", "--name-only", f"{tip}...{ref}", "--", *paths, timeout=INHERIT_GIT_S)
    except (OSError, subprocess.SubprocessError):
        return True
    return r.returncode != 0 or bool(r.stdout.strip())


def _bad_until(bad: dict, retry_s: float) -> float:
    """When approvals already tried on the failing tip of `bad` (state "bad_tip") may run again: retry_s
    (delivery.push_bad_tip_retry_s) after its last failure. With none waiting nothing checks the tip
    again until one arrives (schedule)."""
    return float(bad.get("at") or 0) + retry_s


def _bad_tip_retry_s(d: dict) -> float:
    return _num(d.get("push_bad_tip_retry_s"), DEFAULT_BAD_TIP_RETRY_S, float, 0)


def _tests_only(p: Project, tip: str, head: str) -> bool:
    """`head` changes test files over `tip` and nothing else but what overlap.ignore lists (changesets,
    changelogs, manifests)."""
    globs = overlap.settings(p).get("ignore")
    got = [f for f in _changed_files(p, tip, head) or () if not overlap._ignored(f, globs)]
    return bool(got) and all(slop._is_test(f) for f in got)


def _known_bad(db, rows: list[dict]) -> dict | None:
    """The marker's "bad_tip" for a batch of `rows`: the tip that failed its checks on its own in
    TIP_FAILS batches in a row, with how many leading rows were not tried on it ("fresh"). The batch
    then never checks that tip alone again (batch.Batch._judge)."""
    bad = _queue_state(db).get("bad_tip") or {}
    if not bad.get("tip") or int(bad.get("fails") or 0) < TIP_FAILS:
        return None
    tried = set(bad.get("tried") or [])
    fresh = next((n for n, r in enumerate(rows) if r["id"] in tried), len(rows))
    return {"tip": bad["tip"], "fresh": fresh, "cmd": bad.get("cmd"), "one_run": bad.get("one_run"),
            "ids": [str(i) for i in bad.get("ids") or []] if isinstance(bad.get("ids"), list) else []}


def bad_tip_ids(db) -> list[str]:
    """The failing test ids the known-bad tip's own checks showed (sharedchecks), [] when none is known."""
    bad = _queue_state(db).get("bad_tip") or {}
    if not bad.get("tip") or int(bad.get("fails") or 0) < TIP_FAILS or not isinstance(bad.get("ids"), list):
        return []
    return [str(i) for i in bad["ids"]]


def touches(p: Project, old: str, new: str, files: list[str]) -> bool:
    """A commit in old..new changes one of `files`; True when git cannot tell (a rerun is the safe side)."""
    try:
        r = _git(p, "log", "--format=%H", f"{old}..{new}", "--", *files, timeout=TOUCH_GIT_S)
    except (OSError, subprocess.SubprocessError):
        return True
    return r.returncode != 0 or bool(r.stdout.strip())


def batch_argv(marker: Path) -> list[str]:
    """The batch process (T1's `ttp push --batch`); tests put a stub here."""
    return [sys.executable, "-m", "ttp", "push", "--batch", str(marker)]


def _child_env(p: Project, output: str) -> dict:
    env = {k: v for k, v in os.environ.items() if k not in ("TTP_RUN_DIR", "TTP_TASK", "TTP_TASK_ID", "TTP_RUN_ID", "TTP_PIDNS", "TTP_CGROUP")}
    env.update(PYTHONPATH=str(Path(__file__).resolve().parents[1]), TTP_PROJECT=str(p.base),
               TTP_RUN_DIR=output, TTP_CHECK_OUTPUT_DIR=output)
    return checkdirs.environment(Path(output), env)


def _spawn(p: Project, bid: str, marker: Path, lock, guard=None) -> subprocess.Popen:
    """Start the batch process on `marker`, holding `lock` from its first instant (inherited, as
    push.detach does), in a session of its own so a daemon restart leaves it running. It starts once
    its stdin closes: the go, given after the marker is complete. It runs niced like the workers
    (runner.nice), checks and after_push commands included. `guard` is its check scratch's lock when
    the caller holds it already."""
    output = checkdirs.restore(p.state, read_dict(marker).get("check_run_dir"))
    guard = guard or checkdirs.take_waiting(output)
    try:
        env = _child_env(p, str(output))
        env["TTP_BATCH_LOCK_FD"] = str(lock.fileno())
        env[checkcap.BATCH_ENV] = bid   # its checks' slots and wait logs name the batch (checkcap.batch_of)
        env["TTP_CHECKS_TMP_FD"] = str(guard.fileno())
        with open(marker.with_suffix(".log"), "ab") as out:
            child = subprocess.Popen(batch_argv(marker), cwd=str(p.root), env=env, stdin=subprocess.PIPE,
                                     stdout=out, stderr=subprocess.STDOUT, start_new_session=True,
                                     pass_fds=(lock.fileno(), guard.fileno()))
        locks.label_pid(lock, child.pid, via="push")   # its holder is the batch process (push._start)
        renice(child.pid, nice_level(p.config().get("runner"))[0])
        _children[bid] = child
        return child
    except BaseException:
        checkdirs.finish(output)
        raise
    finally:
        guard.close()
        checkdirs.cleanup(output, whole=True)


def start(p: Project, rows: list[dict], name: str, now: float | None = None, extra: dict | None = None,
          prefix: str = "batch-") -> str | None:
    """Start a batch for `rows` (see due): marker, run lock, rows `batched`, a push_batches row,
    then the detached process. Returns the batch id, or None when nothing started. `extra` goes on the
    marker and `prefix` starts the id (express_start: an express landing's "express" and "express-")."""
    now = time.time() if now is None else now
    db = p.db
    folder = p.state / push.DETACHED
    folder.mkdir(parents=True, exist_ok=True)
    push._prune(folder, now)
    bid = base = prefix + time.strftime("%Y%m%d-%H%M%S", time.localtime(now)) + f"-{os.getpid()}"
    n = 1
    while (folder / f"{bid}.json").exists() or db.one("SELECT id FROM push_batches WHERE id=?", (bid,)):
        n += 1
        bid = f"{base}-{n}"
    marker = folder / f"{bid}.json"
    lock_path = push._run_lock(marker)
    lock = locks.try_take([lock_path], f"push batch {bid}", "the push queue")
    if lock is None:
        return None
    guard = None
    try:
        m = {"v": 1, "kind": "batch", "id": bid, "status": "running", "phase": "push", "pid": None, "started": now,
             "repo": str(p.root), "target": name, "log": str(marker.with_suffix(".log")), "lock": str(lock_path),
             "entries": [{"id": r["id"], "task": r["task"], "branch": r["branch"], "head": r["head"],
                          "ref": f"{REF_PREFIX}{r['id']}"} for r in rows], **(extra or {})}
        if cur := target(p):
            name = f"{cur[0]}/{cur[1]}"     # delivery.push_branch as it is now, whatever the caller read
        m["target"] = name
        m.update(_batch_notes(db, rows))
        m["check_run_dir"] = str(checkdirs.new(p.state, marker, push.scratch_need(p, p.root)))
        m["check_report_dir"] = str(checkdirs.reports(Path(m["check_run_dir"])))
        write_json(marker, m)
        guard = checkdirs.take_waiting(Path(m["check_run_dir"]))   # busy: the rows stay approved for the next tick
        ids = [r["id"] for r in rows]
        with db.tx():
            took = db.conn.execute(f"UPDATE push_queue SET status='batched', batch=?, detail=NULL, updated=? "
                                   f"WHERE status='approved' "
                                   f"AND id IN ({','.join('?' * len(ids))})", (bid, now, *ids)).rowcount
            if took != len(ids):
                raise _Changed()
            db.x("INSERT INTO push_batches(id,marker,target,started) VALUES(?,?,?,?)", (bid, str(marker), name, now))
        # From here on finalize owns the batch: a process that never starts is a batch that died.
        # A step-budget stop waits until its pid is on the marker: one landing in between would leave
        # the batch running with no pid finalize can see, and its dropped stdin pipe would give the go.
        with stepclock.critical():
            child = _spawn(p, bid, marker, lock, guard)
            m["pid"] = child.pid
            write_json(marker, m)
            child.stdin.close()      # the go
        prev = db.one("SELECT * FROM push_batches WHERE outcome='rebooted' AND id!=? ORDER BY started DESC LIMIT 1",
                      (bid,))
        if prev and read_dict(Path(prev["marker"])).get("rerun_by") is None:
            _close_marker(prev, {"rerun_by": bid})
    except (_Changed, checkdirs.Busy):
        if guard:
            guard.close()
        marker.unlink(missing_ok=True)
        checkdirs.finish(Path(m["check_run_dir"]))
        return None
    finally:
        if guard:
            guard.close()
        lock.close()             # the child holds the run lock from here on
    return bid


def _batch_notes(db, rows: list[dict]) -> dict:
    """What start puts on a new batch's marker from the queue's state and its rows: the known-bad tip
    and the tip fix's failing tests, the ids tried on that tip, the setup faults to isolate, what it
    resumes from a rebooted batch, its restart count and the failure the last search learned."""
    m: dict = {}
    if bad := _known_bad(db, rows):
        m["bad_tip"] = bad
    if len(rows) == 1 and rows[0].get("tip_fix") and (tb := _queue_state(db).get("bad_tip") or {}).get("tip"):
        # the lone tip fix (due): its checks also run the tip's failing tests by id (batch.tip_fix_check)
        m["tip_fix"] = {"tip": tb["tip"], "cmd": tb.get("cmd"),
                        "ids": [str(i) for i in tb.get("ids") or []] if isinstance(tb.get("ids"), list) else []}
    if (st_bad := _queue_state(db).get("bad_tip") or {}).get("tip") and st_bad.get("tried"):
        # due leaves these out of its urgent-first pick while the tip is this one: the batch never
        # stops its search for them (batch.Batch._yield_now), or the next batch would stop again
        m["yield_skip"] = {"tip": st_bad["tip"], "ids": list(st_bad["tried"])}
    if iso := _setup_isolate(db):
        m["setup_isolate"] = iso    # alerted setup_fault checks: their next setup fault isolates an entry
    last = db.one("SELECT id, outcome, marker FROM push_batches ORDER BY started DESC LIMIT 1")
    if last and last["outcome"] == "rebooted" and last["marker"] and not read_dict(Path(last["marker"])).get("rerun_by"):
        was, ids = _marker_ids(last["marker"]), [r["id"] for r in rows]
        m["resumes"] = {"batch": last["id"], "kept": [i for i in was if i in ids],
                        "left_out": [i for i in was if i not in ids], "added": [i for i in ids if i not in was]}
    if restarts := max((int(n) if str(n := _detail(r).get("restarts")).isdigit() else 1
                        for r in rows if _detail(r).get("yielded")), default=0):
        m["restarts"] = restarts    # stops for urgent ones its rows had: batch.Batch._may_yield caps them
    kfs = [_detail(r).get("known_fail") for r in rows]
    if kfs and isinstance(kfs[0], dict) and all(k == kfs[0] for k in kfs) and \
            sorted(str(h[0]) for h in kfs[0].get("heads") or [] if isinstance(h, list) and h) == \
            sorted(str(r["id"]) for r in rows):
        m["known_fail"] = kfs[0]    # what the stopped search learned: batch.Batch._known_fail resumes from it
    return m


class _Changed(Exception):
    """Rows left `approved` between due() and start(): nothing starts."""


def _reached(db) -> None:
    """The target's remote answered (or the target changed): its unreachable count and alert end."""
    st = _queue_state(db)
    if st.pop("unreachable", None) is not None:
        db.set_kv(KV, st)


def _note_unreachable(st: dict, b: dict, m: dict, now: float) -> dict | None:
    """Count a batch that failed because the target's remote could not be reached; the count (in
    `st`), or None for any other end."""
    msg, tgt = str(m.get("message") or ""), str(m.get("target") or b["target"] or "")
    if m.get("outcome") != "error" or not UNREACH_RE.match(msg) or "/" not in tgt:
        return None
    un = st.get("unreachable") if (st.get("unreachable") or {}).get("target") == tgt else None
    un = un or {"target": tgt, "remote": tgt.partition("/")[0], "n": 0, "since": now}
    un.update(n=int(un.get("n") or 0) + 1, why=msg[:300], at=now, probe_at=now)
    st["unreachable"] = un
    return un


def _reach_ok(p: Project, name: str, now: float | None = None) -> bool:
    """False while UNREACH_AFTER batches in a row could not reach the remote of target `name`: no
    batch starts, so the queue does not loop on a remote that is down or wrong. The remote is asked
    (a bounded ls-remote through _git) at most every UNREACH_PROBE_S; once it answers with the branch, the
    hold and its alert end. A remote that answers without the branch (a misspelled delivery.push_branch)
    keeps the hold, and the coordinator hears so once (push_target_missing)."""
    db = p.db
    st = _queue_state(db)
    un = st.get("unreachable")
    if not isinstance(un, dict) or un.get("target") != name or int(un.get("n") or 0) < UNREACH_AFTER:
        return True
    now = time.time() if now is None else now
    if now - float(un.get("probe_at") or 0) < UNREACH_PROBE_S:
        return False
    un["probe_at"] = now
    db.set_kv(KV, st)
    remote, _, branch = name.partition("/")
    try:   # --exit-code: 2 when the remote answers but has no such branch (plain ls-remote exits 0 then)
        rc = _git(p, "ls-remote", "--exit-code", "--heads", remote, f"refs/heads/{branch}",
                  timeout=UNREACH_PROBE_TIMEOUT_S).returncode
    except (OSError, subprocess.SubprocessError):
        rc = None
    ok = rc == 0
    if rc == 2 and not un.get("missing"):   # the hold stays: a batch would fail to fetch it again
        un.update(missing=now, why=f"the remote answers, but has no branch `{branch}`")
        db.set_kv(KV, st)
        _event(db, None, "push_target_missing",
               f"the push target {name}: the remote `{remote}` answers, but has no branch `{branch}`; push "
               f"batches stay stopped until delivery.push_branch names a branch it has", queued=False)
    if ok:
        _reached(db)
        _event(db, None, "push_target_reachable", f"the push target {name} answers again; push batches go on",
               queued=False)
    return ok


def _remote_up(p: Project, name: str, now: float | None = None) -> bool:
    """One cheap read-only ask (a bounded `git ls-remote`) that the remote of target `name` answers,
    before a batch is built: while it does not, no batch starts and no approval's try is counted. An
    answer is kept REMOTE_UP_S; a silent remote is asked again after REMOTE_DOWN_GAP_S, so the first
    batch starts within about a minute of its return. Going down and coming back are each one event.
    A remote that answers without the branch counts as up (the batch reports that itself)."""
    db = p.db
    now = time.time() if now is None else now
    st = _queue_state(db)
    seen = st.get("remote") if isinstance(st.get("remote"), dict) and st["remote"].get("target") == name else {}
    if seen.get("down"):
        if now - float(seen.get("at") or 0) < REMOTE_DOWN_GAP_S:
            return False
    elif now - float(seen.get("up_at") or 0) < REMOTE_UP_S:
        return True
    remote, _, branch = name.partition("/")
    why = ""
    try:
        r = _git(p, "ls-remote", "--exit-code", "--heads", remote, f"refs/heads/{branch}",
                 timeout=REMOTE_PROBE_TIMEOUT_S)
        rc, why = r.returncode, next(iter(reversed((r.stderr or "").strip().splitlines())), "")
    except (OSError, subprocess.SubprocessError) as e:
        rc, why = None, f"{type(e).__name__}: {e}"
    if rc in (0, 2):
        if rc == 0 and (seen.get("down") or isinstance(st.get("unreachable"), dict)):
            st.pop("unreachable", None)     # it answers with the branch: the stop after failed batches ends too
            _event(db, None, "push_target_reachable", f"the push remote of {name} answers again; push batches go on",
                   queued=False)
        st["remote"] = {"target": name, "up_at": now}
        db.set_kv(KV, st)
        return True
    if not seen.get("down"):
        _event(db, None, "push_remote_down",
               f"the push remote of {name} does not answer ({str(why)[:200] or 'no answer'}); no batch is built and "
               f"no approval's try is counted until it does (asked every {REMOTE_DOWN_GAP_S} s)", queued=False)
    st["remote"] = {"target": name, "down": float(seen.get("down") or now), "at": now, "why": str(why)[:300]}
    db.set_kv(KV, st)
    return False


def _forget_moved_tip(p: Project, remote: str, branch: str) -> None:
    """Drop the failing tip once the branch has moved past it (as last fetched): that clears its alert."""
    db = p.db
    st = _queue_state(db)
    bad = st.get("bad_tip") or {}
    if bad.get("tip") and (now := _tracking_tip(p, remote, branch)) and now != bad["tip"]:
        st.pop("bad_tip", None)
        db.set_kv(KV, st)


LOCK_WHY = "another push holds its turn"


def turn_reserved(p: Project, now: float | None = None) -> bool:
    """Whether the push queue holds the next turn on the push lock for its due batch (reserve_turn):
    single pushes that are not urgent wait for it (push.take). The tick renews it each pass, so a dead
    daemon frees the pushes within TURN_TTL_S; it never holds them past TURN_MAX_S."""
    now = time.time() if now is None else now
    t = _queue_state(p.db).get("turn")
    return (isinstance(t, dict) and now - float(t.get("at") or 0) < TURN_TTL_S
            and now - float(t.get("since") or now) < TURN_MAX_S)


def reserve_turn(p: Project, now: float, off: bool = False) -> None:
    """Reserve the next push turn for the due batch, or release it (`off`). Written when it changes
    or is about to lapse, not every tick."""
    db = p.db
    st = _queue_state(db)
    t = st.get("turn") if isinstance(st.get("turn"), dict) else None
    if off:
        if t is not None:
            st.pop("turn", None)
            db.set_kv(KV, st)
        return
    if t is None or now - float(t.get("at") or 0) >= TURN_TTL_S / TURN_RENEW_DIV:
        live = t is not None and now - float(t.get("at") or 0) < TURN_TTL_S
        st["turn"] = {"since": float(t["since"]) if live else now, "at": now}
        db.set_kv(KV, st)


def _told_why(p: Project, why: str, log: Callable[[str], None]) -> None:
    """Remember why no batch started (`why`, "" once one did): a changed reason is logged once, a
    steady one never again."""
    db = p.db
    st = _queue_state(db)
    if (st.get("why") or "") == why:
        return
    st["why"] = why
    db.set_kv(KV, st)
    if why:
        log(f"push queue: no batch started: {why}")


def schedule(p: Project, cfg: dict | None = None, log: Callable[[str], None] = lambda m: None) -> str | None:
    """The tick's start step: send back approvals for another target, then start a batch if one is
    due. Cheap while nothing is approved: no locks, and no git unless a failing tip is remembered."""
    db = p.db
    if not enabled(p, cfg):
        return None
    if (_queue_state(db).get("bad_tip") or {}).get("tip") and (tgt := target(p)):
        _forget_moved_tip(p, *tgt)
    if isinstance(un := _queue_state(db).get("unreachable"), dict) and un.get("target") != "/".join(target(p) or ()):
        _reached(db)    # delivery.push_branch changed: the old remote's count and alert are over
    if not db.one("SELECT id FROM push_queue WHERE status='approved' LIMIT 1"):
        return None
    tgt = target(p)
    if not tgt:
        return None
    name = f"{tgt[0]}/{tgt[1]}"
    if not _remote_up(p, name):
        return None     # no batch is built (and no try counted) while the remote does not answer
    if not _reach_ok(p, name):
        return None
    if retarget(p, name):
        log(f"push queue: approvals for an old target sent back to their reviews (target now {name})")
    if bid := express_auto(p, name, log):
        return bid
    now = time.time()
    rows, why = due(p, now=now, cfg=cfg)
    if not rows and why == LOCK_WHY and due(p, now=now, cfg=cfg, lock=False)[0]:
        reserve_turn(p, now)    # the batch is due: single pushes yield the next turn to it
    else:
        reserve_turn(p, now, off=True)
    _told_why(p, "" if rows else why, log)
    if not rows:
        return None
    if held := _cycle_held(p, cfg):   # its checks would be cut: the batch starts once the cycle is over
        if db.kv(CYCLE_SAID_KEY) != held:
            db.set_kv(CYCLE_SAID_KEY, held)
            log(f"push queue: no new batch starts: {held}")
        return None
    if db.kv(CYCLE_SAID_KEY):
        db.set_kv(CYCLE_SAID_KEY, None)
    bid = start(p, rows, name)
    if bid:
        log(f"push queue: started {bid} with {len(rows)} approval{'s' if len(rows) > 1 else ''} ({why})")
    return bid


# finalize -----------------------------------------------------------------------------------------
def alive(marker: Path) -> tuple[bool, dict]:
    """(whether the batch process of `marker` runs, the marker as read after testing its lock), in
    the order push.result uses: read the marker, test the lock it names, read it again. A lock field
    that changed meanwhile (the batch moved to its after_push lock) is tested again. A batch is dead
    when it is not finished and its current lock is free; a missing marker is a dead batch."""
    m = read_dict(marker)
    for _ in range(MARKER_READS):
        lock = m.get("lock")
        free = locks.any_free([Path(lock)]) if lock else True
        again = read_dict(marker)
        if again.get("lock") == lock:
            return not free and again.get("phase") != "finished", again
        m = again
    return False, m


def holding(db, task_id: int) -> tuple[bool, str] | None:
    """Whether the queue holds `task_id` (an open row) and whether it is alive on it, with words; None
    when no open row holds it. Alive: the batch holding it runs, or the row waits (approved or
    held) while the queue is not stalled (fewer than DYING_AFTER deaths in a row, no landing alert
    since the row came). A dead batch or a stalled queue pages through its own events (push_batch_died,
    push_queue_dying, LANDING_ALERT)."""
    row = db.one("SELECT status, batch, created FROM push_queue WHERE task=? AND status IN ('approved','batched','held') "
                 "ORDER BY id DESC LIMIT 1", (task_id,))
    if not row:
        return None
    if row["status"] == "batched":
        b = db.one("SELECT marker FROM push_batches WHERE id=? AND finalized IS NULL", (row["batch"],))
        live = bool(b) and alive(Path(b["marker"]))[0]
        return live, f"push batch {row['batch']} {'running' if live else 'not running'}"
    st = _queue_state(db)
    stalled = (int(st.get("deaths") or 0) >= DYING_AFTER
               or float(st.get("landing_told") or 0) >= float(row["created"]))
    return not stalled, f"push queue ({row['status']}{', stalled' if stalled else ''})"


def _reap_child(bid: str) -> None:
    child = _children.get(bid)
    if child is not None and child.poll() is not None:
        _children.pop(bid, None)


def _detail(r: dict) -> dict:
    try:
        d = json.loads(r.get("detail") or "{}")
    except ValueError:
        d = {}
    return d if isinstance(d, dict) else {}


def _tail_of(m: dict, detail: dict | None = None, n: int = TAIL_LINES) -> str:
    tail = str((detail or {}).get("tail") or "")
    return "\n".join((tail or push._detach_log_tail(m.get("log"), n)).splitlines()[-n:])


def _reboot_in(p: Project, started: float, now: float) -> float | None:
    """The first host boot after `started` and by `now`: one the daemon recorded (DB.boots), or this
    boot's own time while the daemon has not recorded it yet. None when the host did not reboot."""
    times = [float(x.get("boot_time") or x["ts"]) for x in p.db.boots(started)]
    if (this := runner.boot_time()) is not None:
        times.append(this)
    return min((t for t in times if started < t <= now), default=None)


def _close_marker(b: dict, extra: dict | None = None) -> None:
    """Rewrite the batch's marker as finished with the DB row's outcome and end (atomic, never inside a
    transaction), so a file never stays `running` once its row is final. A live batch is left alone."""
    marker = Path(b["marker"])
    m = read_dict(marker)
    if not m or m.get("kind") != "batch" or not b.get("finalized"):
        return
    if m.get("status") == "finished" and m.get("outcome") and not extra:
        return
    if locks.any_free([Path(m["lock"])]) is False:
        return
    m.update(extra or {})
    if m.get("status") != "finished" or not m.get("outcome"):
        m.update(status="finished", phase="finished", outcome=b["outcome"], ended=b["ended"])
    write_json(marker, m)


def close_strays(p: Project) -> list[str]:
    """At daemon start: close the marker of every batch whose DB row is already final but whose file
    still says `running`. Rows still live are left alone."""
    done = []
    rows = p.db.q("SELECT * FROM push_batches WHERE finalized IS NOT NULL ORDER BY started")
    for i, b in enumerate(rows):
        m = read_dict(Path(b["marker"]))
        if m and m.get("kind") == "batch" and m.get("status") == "running" and not m.get("outcome"):
            nxt = next((r["id"] for r in rows[i + 1:]), None) if b["outcome"] == "rebooted" else None
            _close_marker(b, {"rerun_by": nxt} if nxt else None)
            done.append(b["id"])
    return done


def _died(p: Project, b: dict, m: dict, alert: Callable, why: str, now: float, queued: bool = False,
          rebooted: float | None = None, upgraded: str = "") -> None:
    was = p.db.one("SELECT finalized FROM push_batches WHERE id=?", (b["id"],))
    _died_db(p, b, m, alert, why, now, queued, rebooted, upgraded)
    if was and was["finalized"] is None:
        row = p.db.one("SELECT * FROM push_batches WHERE id=?", (b["id"],))
        if row and row["finalized"]:
            _close_marker(row)


def _died_db(p: Project, b: dict, m: dict, alert: Callable, why: str, now: float, queued: bool = False,
             rebooted: float | None = None, upgraded: str = "") -> None:
    """A batch that ended without a usable outcome: its rows go back to approved, a try counted, and
    the queue backs off. DYING_AFTER of them in a row raise push_queue_dying. `queued`: the event
    needs the coordinator (something is left that the queue cannot recover). `rebooted`: the boot
    that cut it short; then no try is counted, nothing backs off and the batch runs again at once
    (due), as the batch itself never failed. `upgraded`: the runtime version installed under a batch an
    unexpected exception ended (batch.run_batch); it is let off the same way."""
    db = p.db
    outcome = "error" if m.get("outcome") == "error" else "rebooted" if rebooted else "died"
    with db.tx():
        if not db.conn.execute("UPDATE push_batches SET outcome=?, ended=?, finalized=?, after_push='skipped', "
                               "after_finalized=? WHERE id=? AND finalized IS NULL",
                               (outcome, now, now, now, b["id"])).rowcount:
            return
        rows = db.q("SELECT id, tries FROM push_queue WHERE batch=? AND status='batched'", (b["id"],))
        if rebooted or upgraded:
            db.x("UPDATE push_queue SET status='approved', updated=? WHERE batch=? AND status='batched'",
                 (now, b["id"]))
            st = _queue_state(db)
            st.pop("backoff_until", None)
            db.set_kv(KV, st)
            cause = (f"by the {timefmt.short(rebooted, p, now)} reboot" if rebooted else
                     f"by the runtime upgrade to {upgraded} ({str(m.get('message') or '')[:200]})")
            _event(db, None, "push_batch_died",
                   f"push batch {b['id']} was cut short {cause}; {len(rows)} approval"
                   f"{'s' if len(rows) != 1 else ''} back in the queue, run again at once", queued=False)
            push._forget_lock(Path(b["marker"]))
            return
        # A remote that did not answer is no fault of the entries or the batch: no try, no death and no
        # backoff are counted; _remote_up holds the next batch until the remote answers.
        reach = m.get("outcome") == "error" and bool(
            UNREACH_RE.match(str(m.get("message") or "")) or REACH_RE.search(str(m.get("message") or "")))
        db.x("UPDATE push_queue SET status='approved', tries=tries+?, updated=? WHERE batch=? AND status='batched'",
             (0 if reach else 1, now, b["id"]))
        tries = max([r["tries"] + 1 for r in rows] or [1])
        st = _queue_state(db)
        if reach:
            st.pop("backoff_until", None)
            st["remote"] = {"target": str(m.get("target") or b["target"] or ""), "down": now, "at": now,
                            "why": str(m.get("message") or "")[:300]}
        else:
            st["deaths"] = int(st.get("deaths") or 0) + 1
            st["backoff_until"] = now + min(BACKOFF_MAX_S, BACKOFF_STEP_S * tries)
        un = _note_unreachable(st, b, m, now)
        stop = bool(un and un["n"] >= UNREACH_AFTER)
        tell = stop and not un.get("alerted")
        if tell:
            un["alerted"] = now
        same = _fail_streak(db, st, b["target"], outcome, why, now, m.get("tip"))
        db.set_kv(KV, st)
        if same:
            _event(db, None, "push_same_failure", same, queued=True, severity="high")
        _event(db, None, "push_batch_died",
               f"push batch {b['id']} {why}; {len(rows)} approval{'s' if len(rows) != 1 else ''} back in the queue, "
               + (f"no batch starts until its remote answers (asked every {UNREACH_PROBE_S // MIN_S} min)" if stop
                  else f"no try counted; the remote is asked every {REMOTE_DOWN_GAP_S} s and the batch runs once it answers"
                  if reach else f"retried after {st['backoff_until'] - now:.0f} s"),
               queued=queued, severity="high" if queued else "normal")
    push._forget_lock(Path(b["marker"]))     # dead: nothing holds it; the next batch has its own
    if tell:
        setting = str(_delivery(p).get("push_branch") or "").strip() or "(unset)"
        alert(UNREACH_ALERT, f"Push batches to {un['target']} failed {un['n']} times in a row because the remote "
                             f"`{un['remote']}` cannot be reached or has no branch `{un['target'].partition('/')[2]}` "
                             f"({un['why'][:200]}). delivery.push_branch is "
                             f"`{setting}`. The push queue starts no more batches for it: it asks the remote every "
                             f"{UNREACH_PROBE_S // MIN_S} min without a model call and goes on once it answers with the branch or "
                             f"delivery.push_branch changes. If the remote is wrong, the coordinator points "
                             f"delivery.push_branch at one that can be reached.", severity="high")
    elif stop:
        pass    # one alarm for the remote: push_queue_dying would only repeat it
    elif st["deaths"] >= DYING_AFTER:
        alert("push_queue_dying", f"The last {st['deaths']} push batches ended without finishing ({why}). The "
                                  f"approvals stay queued and are retried with a growing pause. Log: {m.get('log') or '?'}",
              severity="high")


def _sha_on_remote(repo: Path, remote: str, branch: str, sha: str, fetch: bool) -> bool | None:
    """Whether `sha` is on remote/branch: the tracking ref first (a push that went through moved it),
    then a bounded fetch when asked. None when the branch cannot be read."""
    if fetch:
        try:
            if gitmemo.run(["git", "-C", str(repo), "fetch", "-q", remote,
                            f"+refs/heads/{branch}:refs/remotes/{remote}/{branch}"], stdin=subprocess.DEVNULL,
                            capture_output=True, timeout=RECOVER_FETCH_S,
                            env={**os.environ, "GIT_TERMINAL_PROMPT": "0"}).returncode != 0:
                return None
        except (OSError, subprocess.TimeoutExpired):
            return None
    try:
        tip = gitmemo.run(["git", "-C", str(repo), "rev-parse", "--verify", "--quiet",
                           f"refs/remotes/{remote}/{branch}^{{commit}}"], text=True, capture_output=True,
                          stdin=subprocess.DEVNULL).stdout.strip()
        if not tip:
            return None
        return on_branch(repo, sha, tip)
    except (OSError, subprocess.SubprocessError):
        return None


def _recover_batch(p: Project, b: dict, marker: Path, m: dict, now: float) -> dict | None:
    """A batch that died with no outcome but had begun `git push` (batch.Batch._mark_pushing). If
    that head is on the branch, the push went through: the marker gets the outcome it would have
    written (pushed, with each entry's result), so finalize applies it and resumes its after_push,
    and no entry goes back to be pushed again. If it is not, the batch died as usual. While the
    branch cannot be read: None (asked again later), until RECOVER_S from the first such look (not from
    the push: a long unreachable spell must not use the window up; kept in the marker as pushing.first_checked,
    so a restart keeps it), then the batch died with `unverified` set."""
    pg = m["pushing"]
    sha = str(pg.get("sha") or "")
    remote, _, branch = str(b["target"] or "").partition("/")
    if not (_HEX40.fullmatch(sha) and remote and branch):
        return m
    repo = Path(m.get("repo") or p.root)
    on = _sha_on_remote(repo, remote, branch, sha, fetch=False) or None   # not on the tracking ref: ask the remote
    if on is None and now - _recover_asked.get(b["id"], 0) >= RECOVER_GAP_S:
        _recover_asked[b["id"]] = now
        on = _sha_on_remote(repo, remote, branch, sha, fetch=True)
    if on is None:
        try:
            since = float(pg["first_checked"])
        except (KeyError, TypeError, ValueError):
            since = now                                 # counted from the first look, kept across restarts
            fresh = dict(read_dict(marker) or m)
            fresh["pushing"] = {**(fresh.get("pushing") if isinstance(fresh.get("pushing"), dict) else pg),
                                "first_checked": now}
            write_json(marker, fresh)
        if now - since < RECOVER_S:
            return None
        _recover_asked.pop(b["id"], None)
        return {**m, "unverified": sha}
    _recover_asked.pop(b["id"], None)
    if not on:
        return m
    also = push.fast_forward_list(_delivery(p).get("fast_forward_also"))
    m = dict(read_dict(marker) or m)
    m.update(outcome="pushed", pushed_sha=sha, tip=pg.get("tip"), version=pg.get("version"),
             results=pg.get("results") or [], checks=pg.get("checks") or {}, rounds=pg.get("rounds"),
             message=None, recovered=now)
    mirrors = [f"{x['remote']}/{x['branch']}" for x in push.mirror_list(_delivery(p).get("mirror_remotes"))]
    if also or mirrors:
        m["fast_forward"] = [f"not ff {x}: the batch stopped after its push, before this step (a reboot?); "
                             f"not run" for x in also] + \
                            [f"not mirrored {x}: the batch stopped after its push, before this step (a reboot?); "
                             f"not run" for x in mirrors]
    write_json(marker, m)
    _event(p.db, None, "push_batch_recovered", f"push batch {b['id']} stopped after pushing {_short_sha(sha)} to "
                                               f"{b['target']}, before it wrote its outcome (a reboot?); it is on the "
                                               f"branch, so the batch counts as pushed", queued=False)
    return m


def _settle_batch(p: Project, tid: int, b: dict, m: dict, now: float) -> None:
    """Move a review on from the rows of its latest approval, inside finalize's transaction."""
    db = p.db
    task = db.task(tid)
    rows = db.q("SELECT * FROM push_queue WHERE task=? ORDER BY id", (tid,))
    if not task or not rows:
        return
    here = [r for r in rows if r["batch"] == b["id"]]
    if task["status"] != "pushing":
        # Cancelled or requeued while its rows were in the batch: report what became of them.
        landed = [r for r in here if r["status"] in ("pushed", "landed")]
        _event(db, task, "push_reported",
               f"#{tid} {task['title']} ({task['status']}): batch {b['id']} " + "; ".join(
                   f"{r['branch'] or '?'} at {_short_sha(r['head'])}: {r['status']}" for r in here),
               queued=bool(landed))
        return
    current = [r for r in rows if r["created"] == rows[-1]["created"]]   # one approval's rows share it
    states = {r["status"] for r in current}
    prev = load_result(task["result"])
    summary = str(prev.get("summary") or "")
    target = b["target"]
    # Counted from its events: each hand-off replaces the review's result.
    trims = db.one("SELECT COUNT(*) n FROM events WHERE task=? AND kind='task_requeued' AND text LIKE ?",
                   (tid, f"%{TRIM_EVENT}%"))["n"]
    trim = None
    if "check_failed" in states and trims < conflictfix.TRIM_MAX:
        r = next(r for r in current if r["status"] == "check_failed")
        dt = _detail(r)
        trim = conflictfix.cap_failure(str(dt.get("tail") or ""), _delivery(p).get("push_cap_tests"),
                                       push.detail_one_run(dt))
    args = (p, task, b, m, prev, summary, target)
    if carry.state(db, tid) and (kind := carry.settle_kind(states, trim)):
        return carry.on_settle(p, task, kind, b, m, now, _after_push_set(p, None))
    if trim:
        _settle_trimmed(*args, r, trim, trims)
    elif "check_failed" in states:
        _settle_check_failed(*args, current)
    elif "refused" in states:
        r = next(r for r in current if r["status"] == "refused")
        d = _detail(r)
        why = str(d.get("why") or d.get("message") or _tail_of(m, d, BRIEF_TAIL_LINES) or "the batch refused it")
        reason = f"push refused: {why}"[:500]
        db.update_task(tid, status="blocked", blocked_reason=reason,
                       result=dump_result({**prev, "status": "blocked", "summary": summary}))
        alerts.raise_blocked(db, task, reason, f"#{tid} {task['title']} → blocked: {reason}")
        _reply(db, task, "blocked", summary, need=reason)
    elif "conflict" in states:
        _settle_conflict(*args, current)
    elif states <= {"pushed", "landed"}:
        _settle_landed(*args, rows, current, now)
    # else: some of its rows are still approved or batched; it keeps waiting.


def _settle_trimmed(p: Project, task: dict, b: dict, m: dict, prev: dict, summary: str, target: str,
                    r: dict, trim, trims: int) -> None:
    """_settle_batch for a review whose push checks failed only on prompt size caps: the change fit alone, not
    with what landed before it. A light run trims it to fit and approves again, instead of a failed
    review and a shared-check failure."""
    db, tid = p.db, task["id"]
    d = _detail(r)
    woke = (f"the push checks `{d.get('cmd') or 'the push checks'}` failed in batch {b['id']} only on prompt "
            f"size caps, on {r['branch'] or '?'} at {_short_sha(r['head'])} merged onto {target}: "
            f"{conflictfix.over_text(trim)}")
    cf = conflictfix.mark(str(r["head"] or ""), r["branch"] or "", target, str(m.get("tip") or ""), [], True,
                          trims + 1, trim=trim)
    _requeue(db, task, woke, {conflictfix.KEY: cf, conflictfix.TRIMS: trims + 1})
    _event(db, task, "task_requeued", f"#{tid} {task['title']}: {woke}; {TRIM_EVENT}", queued=False)


def _settle_check_failed(p: Project, task: dict, b: dict, m: dict, prev: dict, summary: str, target: str,
                    current: list[dict]) -> None:
    """_settle_batch for a review whose push checks failed: it fails as check_only, naming the failing tests."""
    db, tid = p.db, task["id"]
    r = next(r for r in current if r["status"] == "check_failed")
    d = _detail(r)
    cmd, tail = str(d.get("cmd") or "the push checks"), _tail_of(m, d)
    text = (f"the push checks failed on {r['branch'] or '?'} at {_short_sha(r['head'])} in batch {b['id']}: "
            f"`{cmd}`\n{tail}")
    # The review found no code fault: only the checks failed (reviewcap's area cap and the
    # coordinator's effort rules read review_failure and the failing ids).
    ids, complete = sharedchecks.failing_ids(str(d.get("tail") or ""), push.detail_one_run(d))
    db.update_task(tid, status="failed", blocked_reason=None, result=dump_result(
        {**prev, "status": "failed", "summary": f"{text}\n(review: {summary})"[:1500],
         "review_failure": "check_only", sharedchecks.FAILING_KEY: ids, sharedchecks.COMPLETE_KEY: complete,
         "push_failed": {"branch": r["branch"], "head": r["head"], "cmd": cmd, "tail": tail[-1500:],
                         "batch": b["id"]}}))
    # A forward revert that fails its checks never lands: its fix task is released, in the one event.
    text += (n := postland.revert_failed(
        db, task, f"failed its push checks on {', '.join(ids) or 'the push checks'}", tail)) and f"\n{n}"
    _event(db, task, "task_failed", f"#{tid} {task['title']} → failed: {text}", queued=True)
    _reply(db, task, "failed", text)


def _conflict_woke(m: dict, target: str, r: dict, current: list[dict]) -> str:
    """What a push conflict tells the task it wakes: the branch, the target, the files, the failing
    checks and what already landed. Shared by `_settle_conflict` and `carry.on_settle`."""
    d = _detail(r)
    files = ", ".join(str(f) for f in (d.get("files") or [])[:20]) or "?"
    woke = (f"push conflict: {r['branch'] or '?'} at {r['head']} conflicts with {target} at "
            f"{d.get('onto') or m.get('tip') or '?'} in {files}")
    if d.get("cmd"):
        tail = _tail_of({}, d, BRIEF_TAIL_LINES)
        woke += f"; its checks failed after the batch merged both sides' changes: {d['cmd']}"
        if tail:
            woke += f" ({tail[-300:]})"
    done = [x for x in current if x["status"] in ("pushed", "landed")]
    if done:
        woke += "; already landed: " + ", ".join(f"{x['branch'] or '?'} at {_short_sha(x['head'])} ({x['status']} as "
                                                 f"{_short_sha(x['pushed_sha'])})" for x in done)
    return woke


def _approvals_sent(db, tid: int, status: str = "conflict") -> int:
    """The approvals of task `tid` the queue sent back with `status` (conflict fixes cost no review attempt)."""
    return db.one("SELECT COUNT(DISTINCT created) n FROM push_queue WHERE task=? AND status=?", (tid, status))["n"]


def _settle_conflict(p: Project, task: dict, b: dict, m: dict, prev: dict, summary: str, target: str,
                    current: list[dict]) -> None:
    """_settle_batch for a review that conflicted with the target: a conflict fix runs, or from its second
    conflicting batch one rebase task, or past its attempts it fails."""
    db, tid = p.db, task["id"]
    r = next(r for r in current if r["status"] == "conflict")
    d = _detail(r)
    woke = _conflict_woke(m, target, r, current)
    # Conflict fixes cost no review attempt (conflictfix.py): their own count is the approvals the
    # queue sent back, this one included.
    sent = _approvals_sent(db, tid)
    # A forward revert that conflicts never lands as it is: it fails now and its fix task is released.
    rev = postland.revert_failed(db, task, f"conflicted with {target}",
                                 "on " + (", ".join(str(f) for f in (d.get("files") or [])[:20]) or "its rebase"))
    # From its second conflicting batch on, it leaves batching for one rebase task on a branch of its
    # own (auto_rebase), rather than another conflict fix tried again in a later batch.
    held = open_rebase(db, task, str(r["head"] or "")) if sent >= REBASE_AFTER and not rev else None
    rebase = auto_rebase(p, task, r, target, woke) if sent >= REBASE_AFTER and not (held or rev) else None
    if rev or held or rebase or sent > int(task["max_attempts"] or DEFAULT_MAX_ATTEMPTS):
        text = f"{woke}. It keeps conflicting after {sent - 1} conflict fix{'es' if sent != 2 else ''}"
        if rev:
            text = f"{woke}.\n{rev}"
        elif rebase:
            text += f"; the daemon queued #{rebase} to rebase it once more and re-approve it"
        elif held:
            text += f"; rebase task #{held} is still open for it, so no second one was queued"
        db.update_task(tid, status="failed", blocked_reason=None, result=dump_result(
            {**prev, "status": "failed", "summary": text[:1500],
             # a push conflict, not a verdict: the unchanged-head rule never keeps it (reviewreuse.judged)
             "push_conflict": {"branch": r["branch"] or "", "head": str(r["head"] or ""),
                               "files": [str(f) for f in (d.get("files") or [])[:20]]},
             **({"auto_rebase": rebase or held} if rebase or held else {})}))
        # With a rebase queued, nothing is the coordinator's to decide yet: its own failure is.
        _event(db, task, "task_failed", f"#{tid} {task['title']} → failed: {text}", queued=not (rebase or held))
        if not rebase:
            _reply(db, task, "failed", text)
    else:
        raw = [str(f) for f in (d.get("files") or [])]
        textual = bool(raw) and not raw[0].startswith("(the rebase") and not d.get("cmd")
        cf = conflictfix.mark(str(r["head"] or ""), r["branch"] or "", target,
                              str(d.get("onto") or m.get("tip") or ""), raw, textual, sent)
        _requeue(db, task, woke, {conflictfix.KEY: cf})
        _event(db, task, "task_requeued", f"#{tid} {task['title']}: {woke}; its review runs again to settle it"
               + ("" if cf.get("escalate") else " as a light conflict fix"), queued=False)


def _settle_landed(p: Project, task: dict, b: dict, m: dict, prev: dict, summary: str, target: str,
                    rows: list[dict], current: list[dict], now: float) -> None:
    """_settle_batch for a review whose rows all landed: it is done, with what landed and how."""
    db, tid = p.db, task["id"]
    done = [x for x in rows if x["status"] in ("pushed", "landed")]
    last = max(done, key=lambda x: x["id"])
    new = [x for x in current if x["status"] == "pushed"]
    tail = _landing({**last, "status": "pushed" if new else "landed"}, last["target"] or target,
                    _batch_reach(db, last["batch"], b, m), db)
    ff = [str(x) for x in m.get("fast_forward") or []] if new else []
    if ff:   # delivery.fast_forward_also and mirror_remotes, as read back from the remotes
        tail += "; " + "; ".join(f"warning: {x}" if x in push.ff_warnings([x]) else x for x in ff)
    result = {**prev, "status": "done", "summary": f"{summary.rstrip()} ({tail})".strip()[:1500],
              "pushed": [{"branch": x["branch"], "head": x["head"], "sha": x["pushed_sha"], "version": x["version"],
                          "batch": x["batch"], "status": x["status"]} for x in done]}
    if ff:
        result["fast_forward"] = ff
    result.pop("woke", None)
    # Its approval carried across a conflict the batch settled in shared docs (batch.settle_union).
    if carried := [str(_detail(x)["approval_carried"]) for x in current
                   if x["status"] == "pushed" and _detail(x).get("approval_carried")]:
        result["approval_carried"] = carried
        _event(db, task, "approval_carried", f"#{tid} {task['title']}: batch {b['id']} kept its approval: "
                                             f"{carried[0]}", queued=False)
    # How the batch merged its shared docs with the landings before it (batch.Batch._doc_merge).
    if docs := [d for x in current if x["status"] == "pushed" for d in _detail(x).get("doc_merges") or []]:
        result["doc_merges"] = docs
        _event(db, task, "doc_merged", f"#{tid} {task['title']}: batch {b['id']} merged shared docs: "
                                       f"{batch.doc_merge_text(docs)}"[:1500], queued=False)
    db.update_task(tid, status="done", blocked_reason=None, result=dump_result(result))
    # Handled: the coordinator sees it in its next turn's task list; no turn is spent on it.
    _event(db, task, "task_done", f"#{tid} {task['title']} → done ({tail}, batch {b['id']}): {summary[:1200]}",
           queued=False)
    landing = landing_facts(last.get("pushed_sha"), last.get("version"), last.get("target") or target)
    _reply(db, task, "done", _done_text(prev, result["summary"], tail), facts=landing)
    covered = _shipped_tasks(db, task, rows) - {tid}   # a carry task is its own review: nothing else to close
    settle_reviewed(db, now, only=covered)
    post_held(db, covered, f"shipped by review #{tid}: {tail}", facts=landing)


def rebase_head(task: dict) -> str:
    """The conflicting head a push-conflict rebase review (auto_rebase) rebases, from its
    `push_rebase:<head>` label, or ""."""
    try:
        labels = json.loads(task.get("labels") or "[]")
    except (ValueError, TypeError):
        return ""
    for lb in labels if isinstance(labels, list) else []:
        if isinstance(lb, str) and lb.startswith(REBASE_LABEL) and _HEX40.fullmatch(lb[len(REBASE_LABEL):]):
            return lb[len(REBASE_LABEL):]
    return ""


def open_rebase(db, review: dict, head: str) -> int | None:
    """The id of an unfinished rebase task (auto_rebase) that continues `review` or rebases `head`."""
    pats = [f'%"continues:{review["id"]}"%'] + ([f'%"{REBASE_LABEL}{head}"%'] if _HEX40.fullmatch(head) else [])
    r = db.one("SELECT id FROM tasks WHERE id!=? AND labels LIKE ? AND (%s) AND status NOT IN (%s) ORDER BY id"
               % (" OR ".join("labels LIKE ?" for _ in pats), ",".join("?" * len(TERMINAL_TASK_STATES))),
               (review["id"], f'%"{REBASE_LABEL}%', *pats, *TERMINAL_TASK_STATES))
    return r["id"] if r else None


def rebase_branch(branch: str, head: str) -> str:
    """The new branch a rebase task (auto_rebase) delivers on: never the conflicting branch itself."""
    return f"{branch.rstrip('/') or 'ttp'}-rebase-{head[:7]}"


def auto_rebase(p: Project, review: dict, row: dict, target: str, woke: str) -> int | None:
    """When a review's approved head conflicts in a second batch (REBASE_AFTER), or keeps conflicting
    after its attempts, one review task that continues it to rebase that head, on a new branch of its
    own (rebase_branch), onto the push branch's tip, resolve keeping both sides' intents and approve
    the new head again: its id, inside _settle_batch's transaction. None, so the review fails
    to the coordinator as before, when the review is itself such a rebase or continues one, the head
    already had one, a task already continues the review, or the rolling review-task cap
    (coordinator.max_review_tasks_per_day) allows no new review now."""
    db, head = p.db, str(row["head"] or "")
    if not _HEX40.fullmatch(head):
        return None
    seen, t = set(), review
    while t and t["id"] not in seen and len(seen) < REBASE_WALK_MAX:   # the review and the tasks it continues
        seen.add(t["id"])
        if f'"{REBASE_LABEL}' in (t.get("labels") or ""):
            return None
        c = continues_id(t)
        t = db.task(c) if c is not None else None
    if db.one("SELECT id FROM tasks WHERE labels LIKE ? OR labels LIKE ?",
              (f'%"{REBASE_LABEL}{head}"%', f'%"continues:{review["id"]}"%')):
        return None
    cfg = p.config()
    if coord.next_task_slot(db, coord.task_cap(cfg, True), review=True) is not None:
        return None
    try:
        labels = json.loads(review.get("labels") or "[]")
    except (ValueError, TypeError):
        labels = []
    keep = [lb for lb in labels if isinstance(lb, str) and lb.startswith("auto_review:")] \
        if isinstance(labels, list) else []
    branch = row["branch"] or ""
    tier = "deep" if review["tier"] == "deep" else "standard"
    new = rebase_branch(branch, head)
    files = [str(f) for f in (_detail(row).get("files") or []) if str(f) and not str(f).startswith("(the rebase")]
    spec = "\n".join([
        f"Review #{review['id']} ({review['title'][:150]}) passed, but its approved head conflicted in more than "
        f"one push batch: {woke}.",
        f"Branch: {branch or '(none)'} at {head}. Push branch: {target}.",
        *([f"Conflicted files (resolve only these): {', '.join(files[:20])}."] if files else []),
        f"Woken because `push conflict`: fetch, create the new branch {new} at that head in a worktree of your own "
        f"(`git worktree add -b {new} <dir> {head}`), rebase it onto the push branch's current tip and resolve every "
        f"conflict keeping both sides' intents (the one edit you may make). Leave {branch or 'the old branch'} as it "
        "is, and carry no commit but the change's own over the tip.",
        "Then run the project's push checks (delivery.push_checks) on the rebased head with `ttp checks` and fix "
        "only what the resolution broke. Once they pass, commit and hand off `done` with "
        f'"push": [{{"branch": "{new}", "head": "<the rebased head>"}}] to approve it into the push queue again.',
        "If the conflict needs a decision about either change's intent, hand off `failed` saying what it is.",
        "Return the rebased head and the check results."])
    rid = db.add_task(f"Rebase {branch or _short_sha(head)} onto {target} after push conflicts (review #{review['id']})",
                      spec, kind="review", tier=tier, priority=review["priority"], origin="daemon",
                      reply_chat=review["reply_chat"],
                      budget_usd=float(((cfg.get("budget") or {}).get("task_default_usd") or {}).get(tier, DEFAULT_TASK_USD)),
                      depends_on=[d for d in dependency_ids(review) if isinstance(d, int)],
                      labels=[*keep, f"continues:{review['id']}", f"{REBASE_LABEL}{head}"], **pin_of(review))
    return rid


# reviewed code tasks ------------------------------------------------------------------------------
# The tasks whose branch a review's push ships: a code task, or any other kind that committed on a branch
# of its own (a question or work task, a `continue:` hop that kept its parent's kind). Not a review, and
# not a harness task: the harness lands its branch itself (harnesstree).
BRANCH_KINDS = "kind NOT IN ('review','harness')"


def _shipped_tasks(db, review: dict, rows: list[dict], code: list[dict] | BranchIndex | None = None,
                    follow: bool = True) -> set[int]:
    """The tasks whose work a review's push ships: its parent and dependencies, the task its title or
    label names, the tasks (BRANCH_KINDS) whose branch it pushed or (naming no subject) its spec names, and,
    with `follow`, the tasks each of those continues (a fix carries the change it fixes)."""
    ids = {d for d in dependency_ids(review) if isinstance(d, int)}
    ids |= {i for i in (review.get("parent"), review_subject(review)) if isinstance(i, int)}
    branches = {r["branch"] for r in rows if r["branch"]}
    if code is None:
        code = db.q("SELECT id, branch, labels FROM tasks WHERE %s AND branch IS NOT NULL AND branch!=''"
                    % BRANCH_KINDS)
    index = code if isinstance(code, BranchIndex) else BranchIndex(code)
    ids |= {i for b in branches for i in index.by_branch.get(b, ())} | reviewed_ids(review, index)
    if not follow:
        return ids
    out: set[int] = set()
    while ids:
        i = ids.pop()
        if i not in out:
            out.add(i)
            t = db.one("SELECT labels FROM tasks WHERE id=? AND %s" % BRANCH_KINDS, (i,))
            if t and (c := continues_id(t)) is not None:
                ids.add(c)
    return out


def settle_reviewed(db, now: float | None = None, only: set[int] | None = None) -> list[int]:
    """Close the tasks left in 'review' whose work shipped: code tasks, and those of another kind
    (BRANCH_KINDS) with a branch on record. The latest review covering one (see _shipped_tasks) is done, and
    the push queue pushed or landed its approval since the task entered review.
    A review that settles a push conflict on a branch of its own ships the task as well. `only`
    limits it to those task ids. Returns the ids closed. No git, no model."""
    now = time.time() if now is None else now
    todo = [t for t in db.q("SELECT * FROM tasks WHERE status='review' AND (kind='code' OR (%s AND branch IS NOT "
                            "NULL AND branch!='')) ORDER BY id" % BRANCH_KINDS)
            if only is None or t["id"] in only]
    if not todo:
        return []
    since = db.review_since()
    code = BranchIndex(db.q("SELECT id, branch, labels FROM tasks WHERE %s AND branch IS NOT NULL "
                            "AND branch!=''" % BRANCH_KINDS))
    reviews = db.q("SELECT * FROM tasks WHERE kind='review' AND status!='cancelled' AND id>? ORDER BY id DESC",
                   (min(t["id"] for t in todo),))
    rows: dict[int, list[dict]] = {}
    for r in db.q("SELECT * FROM push_queue WHERE task IN (%s) ORDER BY id" % ",".join("?" * len(reviews)),
                  [r["id"] for r in reviews]) if reviews else []:
        rows.setdefault(r["task"], []).append(r)
    covers: dict[int, set[int]] = {}
    closed = []
    for t in todo:
        latest = None
        for r in reviews:
            if r["id"] not in covers:
                covers[r["id"]] = _shipped_tasks(db, r, rows.get(r["id"], []), code)
            if t["id"] in covers[r["id"]]:
                latest = r
                break
        if not latest or latest["status"] != "done":
            continue
        shipped = [x for x in rows.get(latest["id"], []) if x["status"] in ("pushed", "landed")
                   and float(x["updated"] or 0) >= float(since.get(t["id"]) or 0)]
        if not shipped:
            continue
        last = max(shipped, key=lambda x: x["id"])
        tail = f"shipped by review #{latest['id']}: " + _landing(last, last["target"], _batch_reach(db, last["batch"]), db)
        landing = landing_facts(last.get("pushed_sha"), last.get("version"), last.get("target"))
        prev = load_result(t["result"])
        summary = str(prev.get("summary") or "")
        result = {**prev, "status": "done", "summary": f"{summary.rstrip()} ({tail})".strip()[:1500],
                  "shipped_by": latest["id"],
                  "pushed": [{"branch": x["branch"], "head": x["head"], "sha": x["pushed_sha"], "version": x["version"],
                              "batch": x["batch"], "status": x["status"]} for x in shipped]}
        result.pop(replymsg.HELD, None)   # its reply below is the one post: a held one never follows it
        with db.tx():
            if not db.conn.execute("UPDATE tasks SET status='done', blocked_reason=NULL, result=?, updated=? "
                                   "WHERE id=? AND status='review'", (dump_result(result), now, t["id"])).rowcount:
                continue
            _event(db, t, "task_done", f"#{t['id']} {t['title']} → done ({tail})", queued=False)
            _reply(db, t, "done", _done_text(prev, result["summary"], tail), facts=landing)
        closed.append(t["id"])
    return closed


def _apply_rows(db, rows: list[dict], results: dict, m: dict, now: float) -> list[int]:
    """Move each of a finishing batch's rows to what the batch made of it (_apply); returns the tasks of
    the rows that landed."""
    outcome = str(m.get("outcome"))
    sha, version, tip = m.get("pushed_sha"), m.get("version"), m.get("tip")
    shipped: list[int] = []
    for r in rows:
        res = results.get(r["id"]) or {}
        status = res.get("status") if res.get("status") in ROW_RESULTS else (
            "refused" if outcome == "refused" else "requeued")
        detail = res.get("detail") if isinstance(res.get("detail"), dict) else None
        if outcome == "refused" and not detail:
            detail = {"why": str(m.get("message") or "")[:2000] or None}
        text = json.dumps(detail)[:8000] if detail else None
        if status in ("pushed", "landed"):
            shipped.append(r["task"])
            own = res.get("sha") if isinstance(res.get("sha"), str) and _HEX40.fullmatch(res["sha"]) else None
            db.x("UPDATE push_queue SET status=?, pushed_sha=?, landed_sha=?, version=?, detail=?, updated=? "
                 "WHERE id=?", (status, sha or tip, own or sha or tip, version, text, now, r["id"]))
        elif status in ("conflict", "check_failed", "refused"):
            db.x("UPDATE push_queue SET status=?, detail=?, updated=? WHERE id=?", (status, text, now, r["id"]))
        elif status == "scope_held":   # its push needs a token scope the credential lacks (scopehold)
            db.x("UPDATE push_queue SET status='held', detail=?, updated=? WHERE id=?", (text, now, r["id"]))
        else:   # requeued, or the batch did not get to it (busy, moved, rejected, tip_failed)
            db.x("UPDATE push_queue SET status='approved', tries=tries+?, detail=?, updated=? WHERE id=?",
                 (1 if outcome == "moved" else 0, text, now, r["id"]))
    return shipped


def _apply_tip(db, st: dict, b: dict, m: dict, rows: list[dict], results: dict, now: float) -> list[tuple]:
    """Record in the queue state `st` what a finishing batch showed about the push branch's tip: a tip
    that fails its own checks (bad_tip, its event and, after TIP_FAILS batches, its alert), or one that
    passed or moved; returns the alerts to raise once the batch is finalized (_apply)."""
    outcome, tip = str(m.get("outcome")), m.get("tip")
    later: list[tuple] = []
    bad = st.get("bad_tip") or {}
    d = m.get("tip_check") if isinstance(m.get("tip_check"), dict) else {}
    first = next((x.get("detail") for x in results.values() if isinstance(x.get("detail"), dict)
                  and x["detail"].get("cmd")), {}) or {}
    src = d if d.get("cmd") else first
    cmd = src.get("cmd") or "the push checks"
    if outcome == "tip_failed" and tip:
        same = bad.get("tip") == tip
        fails = int(bad.get("fails") or 0) + 1 if same else 1
        tried = set(bad.get("tried") or []) if same else set()
        # Only the approvals the batch showed do not fix the tip are tried; the rest go first next
        # time. A marker from a release before "tip_tried" counts every approval it carried.
        shown = m.get("tip_tried") if isinstance(m.get("tip_tried"), list) else [r["id"] for r in rows]
        tried |= {r["id"] for r in rows if r["id"] in shown}
        st["bad_tip"] = {"tip": tip, "fails": fails, "tried": sorted(tried), "at": now,
                         "cmd": cmd, "alerted": bool(same and bad.get("alerted")) or fails >= TIP_FAILS,
                         "one_run": push.detail_one_run({**src, "cmd": cmd}),
                         "ids": sharedchecks.failing_ids(str(d.get("tail") or first.get("tail") or ""),
                                                         push.detail_one_run({**src, "cmd": cmd}))[0]}
        if fails >= TIP_FAILS and not (same and bad.get("alerted")):
            later.append((BAD_TIP_ALERT, f"The push branch {b['target']} fails its own checks at {_short_sha(tip)} "
                                         f"(`{cmd}`) in {fails} push batches in a row. The queue no longer checks "
                                         f"that tip alone: it tries approvals not yet tried on it first, and "
                                         f"pushes them if the tip with them passes. This clears once the tip "
                                         f"changes or passes.", "high"))
    elif bad.get("tip") and (outcome == "pushed" or (outcome in ("landed", "nothing") and m.get("tip_passed"))
                             or (tip and tip != bad["tip"])):
        # The tip passed (with what was pushed, or alone), or moved: its alert clears (alerts.holds).
        # A batch that carried nothing, or that the version guard stopped, never showed it passing.
        st.pop("bad_tip", None)
    if outcome in ("pushed", "landed", "nothing"):
        st.pop("backoff_until", None)
        st.pop("auth_wait", None)
    if outcome == "tip_failed" and tip and tip not in (st.get("tips_told") or []):
        st["tips_told"] = ((st.get("tips_told") or []) + [tip])[-TIPS_TOLD:]
        _event(db, None, "push_tip_failed", f"the push branch tip {_short_sha(tip)} of {b['target']} fails its checks: "
                                            f"`{cmd}`\n{_tail_of(m, d or first)}", queued=True, severity="high")
    return later


def _apply(p: Project, b: dict, m: dict, alert: Callable, now: float) -> None:
    """Apply a batch's outcome to its rows and their reviews in one transaction that also stamps the
    batch finalized; a batch already finalized is left alone."""
    db = p.db
    outcome = str(m.get("outcome"))
    results = {}
    for r in m.get("results") or []:
        if isinstance(r, dict) and str(r.get("id", "")).isdigit():
            results[int(r["id"])] = r
    sha, version, tip = m.get("pushed_sha"), m.get("version"), m.get("tip")
    checks = m.get("checks") if isinstance(m.get("checks"), dict) else {}
    later: list[tuple] = []
    with db.tx():
        if not db.conn.execute(
                "UPDATE push_batches SET outcome=?, ended=?, pushed_sha=?, version=?, tip=?, check_runs=?, check_s=?, "
                "check_cpu_s=?, finalized=? WHERE id=? AND finalized IS NULL",
                (outcome, m.get("ended") or now, sha, version, tip, checks.get("runs"), checks.get("seconds"),
                 checks.get("cpu_s"), now, b["id"])).rowcount:
            return
        rows = db.q("SELECT * FROM push_queue WHERE batch=? AND status='batched' ORDER BY id", (b["id"],))
        shipped = _apply_rows(db, rows, results, m, now)
        st = _queue_state(db)
        st["deaths"] = 0
        if outcome != "rejected":
            st.pop("fail_streak", None)   # a batch that got further than the last one: no same failure in a row
        back = [r["id"] for r in db.q("SELECT id FROM push_queue WHERE batch=? AND status='approved'", (b["id"],))]
        st.pop("hold", None)   # the time-boxed hold of older releases; bad_tip replaces it
        later += _apply_tip(db, st, b, m, rows, results, now)
        _flaky_told(db, st, b, m, now)
        _dropped_told(db, b, m)
        if warn := push.ff_warnings(m.get("fast_forward")):
            _event(db, None, "push_not_ff", f"push batch {b['id']} pushed {_short_sha(sha)} to {b['target']}, but "
                                            f"delivery.fast_forward_also or delivery.mirror_remotes did not move "
                                            f"every branch: "
                                            + "; ".join(warn), queued=True)
        if outcome == "worker_loss":   # the host, not the approvals: they keep their place and verdicts
            st["backoff_until"] = max(float(st.get("backoff_until") or 0), now + push.WORKER_LOSS_S)
        if outcome == "script_torn":   # a script outside the change being rewritten in place: the same
            st["backoff_until"] = max(float(st.get("backoff_until") or 0), now + syntaxfault.RETRY_S)
        if outcome == "setup_fault":   # a check that failed before any test ran: the host or its pool
            st["backoff_until"] = max(float(st.get("backoff_until") or 0), now + setupfault.RETRY_S)
        if outcome == "rejected":
            st["backoff_until"] = now + BACKOFF_MAX_S
            why = str(m.get('message') or _tail_of(m, None, BRIEF_TAIL_LINES))[:1500]
            if same := _fail_streak(db, st, b["target"], outcome, why, now, tip):
                _event(db, None, "push_same_failure", same, queued=True, severity="high")
            if auth := bool(AUTH_RE.search(why)):   # the credential: retried once push access works (_auth_back)
                st["auth_wait"] = {"at": now}
            else:
                st.pop("auth_wait", None)
            later.append(("push_rejected", f"The push queue's push to {b['target']} was rejected: {why}. "
                                           f"The approvals stay queued and are retried " + (
                                               f"as soon as push access works again (checked every "
                                               f"{AUTH_PROBE_S / MIN_S:g} min, at the latest in {BACKOFF_MAX_S // MIN_S} "
                                               f"min); this alert clears then." if auth else
                                               f"in {BACKOFF_MAX_S // MIN_S} min."), "high"))
        later += _held_told(p, st, b, m, now, "script_torn") + _held_told(p, st, b, m, now, "setup_fault")
        db.set_kv(KV, st)
        later += _hold_scoped(p, b, m, now)
        for tid in dict.fromkeys(r["task"] for r in rows):
            _settle_batch(p, tid, b, m, now)
        # In the transaction that finalizes the batch: a crash before it commits records them again.
        _reopen_reverted(p, shipped)
        _resolve_upstream(p, shipped, version)
        if outcome in ("moved", "busy", "env_fault", "no_login", "worker_loss", "script_torn", "setup_fault", "rejected", "nothing", "landed", "pushed",
                       "tip_failed", "yielded", "retargeted", "stopped") and back:
            stop = m.get("stop") if outcome == "stopped" and isinstance(m.get("stop"), dict) else {}
            _event(db, None, "push_requeued", f"push batch {b['id']} ended {outcome}: {len(back)} approval"
                                              f"{'s' if len(back) != 1 else ''} back in the queue"
                                              + (f" (stopped by {stop.get('by') or 'request'}: {stop.get('why')})"
                                                 if stop.get("why") else ""), queued=False)
    for key, text, sev in later:
        alert(key, text, severity=sev)


def _hold_scoped(p: Project, b: dict, m: dict, now: float) -> list[tuple]:
    """Rows the batch held because their push needs a token scope the credential lacks (batch
    _hold_scoped): record them under their scope (scopehold.KV) and tell their reviews. Returns the
    alert for each scope not held already: one per condition, until the held changes push."""
    db = p.db
    held = db.q("SELECT q.*, t.title FROM push_queue q LEFT JOIN tasks t ON t.id=q.task WHERE q.batch=? "
                "AND q.status='held' ORDER BY q.id", (b["id"],))
    if not held:
        return []
    rec = db.kv(scopehold.KV) or {}
    d = _delivery(p)
    others = db.one("SELECT COUNT(*) n FROM push_queue WHERE batch=? AND status!='held'", (b["id"],))["n"]
    outcome, sha, msg = str(m.get("outcome")), m.get("pushed_sha"), str(m.get("message") or "")
    if not others:
        rest = "Nothing else was in the batch."
    elif outcome == "pushed":
        rest = f"The rest of the batch was pushed as {_short_sha(sha)}."
    elif outcome == "landed":
        rest = "The rest of the batch was already on the branch."
    else:
        rest = (f"The rest of the batch was not pushed: {OUTCOME_WORDS.get(outcome, outcome)}"
                + (f" ({msg[:300]})" if msg else "") + ".")
    later = []
    for scope in dict.fromkeys(_detail(r).get("scope") or "?" for r in held):
        rows = [r for r in held if (_detail(r).get("scope") or "?") == scope]
        files = list(dict.fromkeys(f for r in rows for f in _detail(r).get("files") or []))
        check = str(_detail(rows[0]).get("check") or scopehold.check_cmd(d, scope))
        prev = rec.get(scope)
        rec[scope] = {"rows": sorted(set((prev or {}).get("rows") or []) | {r["id"] for r in rows}),
                      "since": (prev or {}).get("since") or now, "probe_at": now,
                      "holds": int((prev or {}).get("holds") or 0) + (1 if not prev or prev.get("released") else 0)}
        need = f"needs the token scope `{scope}` for {', '.join(files[:5]) or 'its files'}"
        for r in rows:
            task = db.task(r["task"])
            if task and task["status"] == "pushing":
                db.update_task(r["task"], blocked_reason=f"push held: {need}; back in the queue once `{check}` "
                                                         f"passes"[:500])
            _event(db, task, "push_held", f"#{r['task']} {r['title'] or ''}: push held in batch {b['id']}, "
                                          f"{r['branch'] or '?'} at {_short_sha(r['head'])} {need}", queued=False)
        if prev:
            continue   # the condition's alert is out already
        n = len(rows)
        tasks = "; ".join(f"#{r['task']} {r['title'] or ''} ({r['branch'] or '?'} at {_short_sha(r['head'])})" for r in rows)
        every = scopehold.probe_s(d) / MIN_S
        later.append((f"{scopehold.ALERT}:{scope}",
                      f"The push to {b['target']} was refused: the token it pushes with lacks the `{scope}` scope, "
                      f"needed to change {', '.join(files[:10]) or 'the files it names'}. Held: {tasks}. {rest} "
                      f"A user with the account must grant the scope (on GitHub: {scopehold.grant_hint(scope)}); "
                      f"the held change{'s go' if n != 1 else ' goes'} back into the queue by itself once `{check}` "
                      f"passes (checked every {every:.0f} min).", "high"))
    db.set_kv(scopehold.KV, rec)
    return later


def tend_scope_holds(p: Project, cfg: dict | None = None, now: float | None = None) -> list[int]:
    """Model-free: check each token scope held changes wait for (scopehold.probe, at most every
    delivery.push_scope_probe_s) and put its rows back in the queue once it passes. A scope is over
    (its alert clears, alerts.holds) once none of its rows waits: they pushed, failed or were withdrawn.
    Returns the rows put back."""
    db = p.db
    rec = db.kv(scopehold.KV) or {}
    held = db.q("SELECT * FROM push_queue WHERE status='held' ORDER BY id")
    if not rec and not held:
        return []
    now = time.time() if now is None else now
    d = _delivery(p, cfg)
    before = json.dumps(rec, sort_keys=True)
    by_scope: dict[str, list[dict]] = {}
    for r in held:
        by_scope.setdefault(_detail(r).get("scope") or "?", []).append(r)
    live = {r["id"] for r in db.q("SELECT id FROM push_queue WHERE status IN ('held','approved','batched')")}
    for scope in list(rec):
        rec[scope]["rows"] = [i for i in rec[scope].get("rows") or [] if i in live]
        if not rec[scope]["rows"] and scope not in by_scope:
            del rec[scope]
    back: list[int] = []
    for scope, rows in by_scope.items():
        e = rec.setdefault(scope, {"rows": [r["id"] for r in rows], "since": now, "probe_at": now, "holds": 1})
        if now - float(e.get("probe_at") or 0) < scopehold.probe_s(d, int(e.get("holds") or 1)):
            continue
        ok, out = scopehold.probe(p.root, d, scope)
        e["probe_at"], e["probe"] = now, out
        if not ok:
            continue
        e["released"] = now
        check = scopehold.check_cmd(d, scope)
        with db.tx():
            for r in rows:
                db.x("UPDATE push_queue SET status='approved', detail=?, updated=? WHERE id=? AND status='held'",
                     (json.dumps({**_detail(r), "released": now}), now, r["id"]))
            for tid in dict.fromkeys(r["task"] for r in rows):
                task = db.task(tid)
                if task and task["status"] == "pushing":
                    db.update_task(tid, blocked_reason=None)
                _event(db, task, "push_released", f"#{tid}: the token scope `{scope}` check passed (`{check}`); "
                                                  f"its held push is back in the queue", queued=False)
        back += [r["id"] for r in rows]
    if json.dumps(rec, sort_keys=True) != before:
        db.set_kv(scopehold.KV, rec)
    return back


def resolves_of(p: Project, review_id: int, recorded: bool = False) -> list[tuple[str, dict]]:
    """The upstream note fingerprints (upstream.fingerprint) the change review `review_id` approved
    fixes, each with the task that names it: the `resolves` lists in the hand-offs of the review, of
    the code tasks it covers (push._reviewed_tasks), of the tasks whose commits it accepted (`inherited` in
    its push entries) and of the tasks they continue, plus the open known notes their specs name as
    `[note <fp>]`. A note several hand-offs list goes to the earliest done code task that lists it:
    the one the note was given to, not a later task that only continued or unblocked it. `recorded`: also
    the spec-named notes already recorded fixed for the task that names them (see notes_of)."""
    review = p.db.task(review_id)
    entries = load_result(review.get("result")).get("push") if review else None
    inherited = [p.db.task(int(str(i).lstrip("#"))) for e in (entries if isinstance(entries, list) else [])
                 if isinstance(e, dict) and isinstance(e.get("inherited"), list)
                 for i in e["inherited"] if str(i).lstrip("#").isdigit()]
    seeds = ([review] if review else []) + push._reviewed_tasks(p, str(review_id)) + [t for t in inherited if t]
    return notes_of(note_chain(p, [*seeds, *(r for t in seeds for r in _relanded(p, t))]), recorded)


def note_chain(p: Project, seeds: list[dict]) -> list[dict]:
    """The tasks whose hand-offs may name a note: `seeds` and, from each, its earlier attempts (the
    continues chain), each task once. A review's seeds are itself and the tasks it covers; a task
    that lands its own change seeds itself and what it re-lands."""
    tasks: list[dict] = []
    seen: set[int] = set()
    for t in seeds:
        while t and t["id"] not in seen:
            seen.add(t["id"])
            tasks.append(t)
            c = continues_id(t)
            t = p.db.task(c) if c is not None else None
    return tasks


def notes_of(tasks: list[dict], recorded: bool = False) -> list[tuple[str, dict]]:
    """resolves_of's per-task part: the notes the hand-offs of `tasks` list in `resolves`, then the
    open known notes their specs name as `[note <fp>]`, each note kept with the earliest done code
    task that lists it (reviews and unfinished tasks come last). `recorded` adds the spec-named notes
    whose latest resolution was recorded for that task (_resolution_text), for a revert to reopen."""
    out: dict[str, dict] = {}
    for t in sorted(tasks, key=lambda t: (t.get("kind") == "review", t.get("status") != "done", t["id"])):
        got = load_result(t.get("result")).get("resolves")
        for fp in (got if isinstance(got, list) else [got] if isinstance(got, str) else []):
            fp = str(fp).strip().lower()
            if re.fullmatch(r"[0-9a-f]{16}", fp) and len(out) < RESOLVES_MAX:
                out.setdefault(fp, t)
    for t in tasks:   # a split or fix task may drop `resolves`: the specs still name the notes
        for fp in re.findall(r"\[note ([0-9a-fA-F]{16})\]", str(t.get("spec") or "")):
            fp = fp.lower()
            if len(out) < RESOLVES_MAX and fp not in out and upstream._filed(fp) and (
                    upstream.state(fp) == "open" or recorded and str((upstream.resolution(fp) or {}).get("note", "")
                                                                     ).startswith(f"#{t['id']} ")):
                out[fp] = t
    return list(out.items())


def _resolution_text(t: dict) -> str:
    """What a note's fixed-in record says changed: the task that names it, with its own hand-off's
    summary (its title when it has none), never another task's."""
    summary = " ".join(str(load_result(t.get("result")).get("summary") or "").split())
    return f"#{t['id']} {summary or t.get('title') or ''}"[:300]


def _reopen_reverted(p: Project, review_ids: list[int]) -> None:
    """Reopen (upstream.reopen_note) each note recorded fixed for a task whose change a pushed forward revert
    took off the push branch (the revert's `reverts:<id>` label): its fixed-in version no longer holds.
    The task that re-lands the change (`relands:<id>`) records it again at its own version."""
    for rid in dict.fromkeys(review_ids):
        t = p.db.task(rid)
        for lb in task_labels(t) if t else []:
            if lb.startswith("reverts:") and lb.partition(":")[2].isdigit():
                owner = int(lb.partition(":")[2])
                for fp, _ in resolves_of(p, owner, recorded=True):
                    try:
                        if not upstream.wontfixed(fp) and upstream.reopen_note(fp, f"#{rid} reverted #{owner}", p.name):
                            _event(p.db, None, "upstream_reopened", f"revert #{rid} of #{owner} took out the fix of "
                                   f"upstream note {fp}: it is open again until it is re-landed", queued=False,
                                   severity="low")
                    except (OSError, ValueError) as e:
                        _event(p.db, None, "upstream_resolve_failed", f"could not reopen upstream note {fp} after "
                               f"revert #{rid} ({e})", queued=True)


def _resolve_upstream(p: Project, review_ids: list[int], version: str | None) -> None:
    """Record each upstream note the pushed approvals fix (resolves_of) as fixed in the release the
    batch pushed (upstream.resolve). The same resolution twice is left alone, so a batch applied again
    after a crash adds none; a failure to record is an event, never a failed batch."""
    if not version or not review_ids:
        return
    done, failed = [], []
    for rid in dict.fromkeys(review_ids):
        for fp, t in resolves_of(p, rid):
            try:
                if upstream.wontfixed(fp):
                    continue
                had = upstream.resolution(fp)
                if had and had.get("fixed_in") == str(version).lstrip("v"):
                    continue
                upstream.resolve(fp, version, _resolution_text(t), p.name)
                done.append(fp)
            except (OSError, ValueError) as e:
                failed.append(f"{fp} ({e})")
    if done:
        _event(p.db, None, "upstream_resolved", f"push of {version} resolved upstream note"
                                                f"{'s' if len(done) != 1 else ''} {', '.join(done)}",
               queued=False, severity="low")
    if failed:
        _event(p.db, None, "upstream_resolve_failed", f"push of {version} could not record the resolution of "
                                                      f"upstream notes {'; '.join(failed)[:2000]}. Record it with "
                                                      f"`ttp upstream --resolve <fp> --fixed-in {version}`",
               queued=True)


# a code task that lands its own change (no push-queue batch) records its notes here -------------

OWN_KEY = "own_notes"   # kv mark: the push tip, post-landing mark and landed tasks' last update last fully scanned


def _relanded(p: Project, t: dict) -> list[dict]:
    """The tasks `t` says it re-lands (`relands:<id>` labels) and the code tasks each covers: a fix task
    that re-applies a change the post-landing checks reverted carries the notes of the change's own task
    (the revert names the review that pushed it, whose hand-off lists none)."""
    ids = {lb.partition(":")[2] for lb in task_labels(t)
           if lb.startswith("relands:") and lb.partition(":")[2].isdigit()}
    return [x for r in (p.db.task(int(i)) for i in ids) if r for x in (r, *push._reviewed_tasks(p, str(r["id"])))]


def _first_fixed_in(p: Project, fp: str, tid: int, shas: list[str], tip: str) -> str:
    """The first version that carries task `tid`'s landed commits, confirmed with a single
    upstream.check_fixed_in call: the version its landed commit's own bump reads when the task's
    own push cut the bump (the bump commit is one of its landed commits), else the one at the
    first bump-file change after them on the push branch. "" with no version_bump files, no
    push-branch tip, or when the candidate carries none of them."""
    files = upstream._bump_files(p)
    if not shas or not files or not tip:
        return ""
    version = ""
    for sha in shas:   # its own push cut the bump: a landed commit is the bump commit itself
        at = push.pushed_version(p, p.root, sha)
        if at and at != push.pushed_version(p, p.root, f"{sha}^"):
            version = at
            break
    if not version:   # a push after the landing cut the bump: the first bump-file change after it
        log = _git(p, "log", "--reverse", "--ancestry-path", "--format=%H",
                   *[f"{s}..{tip}" for s in shas], "--", *files)
        for c in log.stdout.split() if log.returncode == 0 else []:
            if version := push.pushed_version(p, p.root, c):
                break
    if not version:
        return ""
    ok, _ = upstream.check_fixed_in(p, fp, version, tid, fetch=False)
    return version if ok else ""


def tend_own_resolves(p: Project) -> list[str]:
    """Record the upstream notes a code task that landed its own change (`ttp push`, no push-queue
    batch) names, each in the first version whose bump commit carries its landed commit: the
    recording _resolve_upstream gives a reviewed batch, for a task with no batch. A note records
    once its hand-off is recorded and its landed commit is on the push branch; a task the post-landing
    checks already dropped records nothing, and a note recorded before a revert is reopened by
    _reopen_reverted. Only notes still open are recorded, each once. Returns the notes recorded."""
    try:
        ref = landed._push_ref(p, p.root)
    except ValueError:
        return []
    tip = landed._commit(p.root, ref)
    handoffs = p.db.q("SELECT COUNT(*) n, MAX(updated) at FROM tasks WHERE id IN (SELECT task FROM task_landings)")[0]
    at = [tip or "", float((p.db.kv(postland.KEY, {}) or {}).get("since") or 0), handoffs["n"], handoffs["at"] or 0]
    if (p.db.kv(OWN_KEY) or {}).get("at") == at:
        return []   # nothing landed and no landed task updated (a hand-off recorded) since the last full scan
    done: list[str] = []
    failed: list[str] = []
    if tip:
        for tid in dict.fromkeys(int(r["task"]) for r in postland.own_landings(p, 0)):   # oldest landing first
            t = p.db.task(tid)
            if not t or t.get("kind") != "code":
                continue   # not its own code landing
            notes = [(fp, note_task) for fp, note_task in notes_of(note_chain(p, [t, *_relanded(p, t)]))
                     if upstream.state(fp) == "open"]   # already recorded (never overwritten) or closed as not a bug
            if not notes:
                continue   # nothing to record: no git work for this task at all
            shas, src = landed.task_shas(p, tid)
            if not shas or landed.check(p, p.root, tid=tid, fetch=False, resolved=(shas, src))[0] != 0:
                continue   # not on the push branch, or the checks dropped it; an undecided NOT_YET or
                # CANNOT answer also records nothing: the note stays with whoever lands it later
            try:
                version = _first_fixed_in(p, notes[0][0], tid, shas, tip)
            except (OSError, ValueError) as e:
                failed.append(f"the notes of #{tid} ({e})")
                continue
            for fp, note_task in notes:
                try:
                    if version:
                        upstream.resolve(fp, version, _resolution_text(note_task), p.name)
                        done.append(fp)
                except (OSError, ValueError) as e:
                    failed.append(f"{fp} ({e})")
    if done:
        _event(p.db, None, "upstream_resolved", f"a task's own landing resolved upstream note"
                                                f"{'s' if len(done) != 1 else ''} {', '.join(done)}",
               queued=False, severity="low")
    if failed:
        _event(p.db, None, "upstream_resolve_failed", f"recording the notes a self-landed task fixes "
                                                      f"failed: {'; '.join(failed)[:2000]}", queued=True)
    if not tip:
        return done   # the tip could not be read: no mark, so the scan retries next tick
    p.db.set_kv(OWN_KEY, {"at": at})   # a full pass; one cut short (a spent git budget) rescans next tick
    return done


def _run_after_push(p: Project, b: dict, m: dict, status: str, alert: Callable, now: float) -> None:
    """Record how the after_push step (the deploy) ended. Reviews stay done whatever it did."""
    db = p.db
    ap = m.get("after_push") if isinstance(m.get("after_push"), dict) else {}
    with db.tx():
        if not db.conn.execute("UPDATE push_batches SET after_push=?, after_finalized=? WHERE id=? AND "
                               "after_finalized IS NULL", (status, now, b["id"])).rowcount:
            return
        what = f"{_short_sha(m.get('pushed_sha'))}" + (f" as {m['version']}" if m.get("version") else "")
        tail = ""
        since = float((m.get("after_deferred") or {}).get("deferred_since") or 0)
        if status == "ok":
            took = (float(ap.get("ended") or 0) - float(ap.get("started") or 0)) if ap.get("ended") else None
            if since:    # the one closing event of a deferral episode
                _event(db, None, "after_push_ok", f"deploy done after deferral: after_push of {what} (batch {b['id']}) "
                       f"succeeded, {_age_text(max(0.0, now - since))} after it was first deferred", queued=False, severity="low")
            else:
                _event(db, None, "after_push_ok", f"after_push of {what} (batch {b['id']}) succeeded"
                                                  + (f" in {took:.0f} s" if took and took > 0 else ""), queued=False)
        elif status == "superseded":
            _event(db, None, "after_push_superseded", f"the deferred after_push of {what} (batch {b['id']}) will not "
                   f"run again: {ap.get('by') or 'a newer push'}'s after_push of {b['target']} replaces it",
                   queued=False, severity="low")
        elif status in ("failed", "timeout", "killed"):
            tail = _tail_of(m, ap)
            how = {"failed": f"failed (exit {ap.get('exit')})", "timeout": "timed out",
                   "killed": "stopped before it finished, also when run once more (host reboots?)"}[status]
            if ap.get("cmd") and status != "killed":
                how += f" in `{ap['cmd']}`"
            text = f"after_push of {what} (batch {b['id']}) {how}. The reviews stay done.\n{tail}"
            _event(db, None, "after_push_failed", text, queued=True, severity="high")
        carry.on_after(p, b, m, status, f"after_push of {what} (batch {b['id']}): {status}", tail, now)
    if status == "failed" and _deploy_alerted(p, m, ap):
        return   # its deploy verdict already sent the one alert, naming each project behind
    if status in ("failed", "timeout", "killed"):
        alert("after_push_failed", f"after_push of {what} (batch {b['id']}) {how}. Log: {m.get('log') or '?'}",
              severity="high")


def _deploy_alerted(p: Project, m: dict, ap: dict) -> bool:
    """A failed after_push whose deploy verdict (`ttp deployed --after-push`, deploy.record) already alerted
    for this commit: one deploy outcome sends one alert, so the push queue sends none of its own."""
    rec = p.db.kv(DEPLOY_ALERTED) or {}
    a, b = str(rec.get("commit") or ""), str(m.get("pushed_sha") or "")
    return (len(min(a, b, key=len)) >= SHA_MATCH_MIN and (a.startswith(b) or b.startswith(a))
            and float(rec.get("at") or 0) >= float(ap.get("started") or 0))


def _after_push_set(p: Project, cfg: dict | None) -> bool:
    v = _delivery(p, cfg).get("after_push")
    if v is None or str(v).strip().lower() in ("", "none"):
        return False
    try:
        return bool(push.scalar_problem(v) or push.check_list(v))   # a malformed one fails, so it is on
    except (TypeError, ValueError):
        return True


def _cycle_held(p: Project, cfg: dict | None) -> str:
    """The line of a power cycle of this host a device broker announced, or "" (cyclenotice.py)."""
    h = cyclenotice.project_held(p, cfg)
    return cyclenotice.line(h, p) if h else ""


def _resume_after_push(p: Project, b: dict, marker: Path, now: float, free: bool = False, deferred: bool = False) -> bool:
    """Run the after_push of a batch whose process died in it once more: the same
    `ttp push --batch <marker>`, which resumes at after_push since the marker has an outcome. It holds
    the batch's after_push lock (not `push:`, so upgrades do not wait for it), passed down as at the
    start, and the marker names it."""
    db = p.db
    lock_path = batch._after_lock(p, b["id"])
    lock = locks.try_take([lock_path], f"push batch {b['id']} after_push (resumed)", "the push queue")
    if lock is None:
        return False
    guard = None
    try:
        try:
            guard = checkdirs.take_waiting(checkdirs.restore(p.state, read_dict(marker).get("check_run_dir")))
        except checkdirs.Busy:
            return False   # the next tick tries again, no resume spent
        except OSError:
            pass   # _spawn raises it once the resume is counted
        # One the batch itself held for a power-cycle notice (`free`) spends no resume.
        if not db.conn.execute("UPDATE push_batches SET after_tries=after_tries+? WHERE id=? AND (after_tries<? OR ?) "
                               "AND after_finalized IS NULL", (0 if free else 1, b["id"], MAX_RESUMES,
                                                               int(free))).rowcount:
            return False
        m = read_dict(marker)
        for k in ("after_held", "held_said"):
            m.pop(k, None)
        if deferred:     # its deferred outcome goes, so the batch runs after_push again (batch._resume)
            m.pop("after_push", None)
        m.update(lock=str(lock_path), phase="after_push", resumed=now)
        write_json(marker, m)
        child, guard = _spawn(p, b["id"], marker, lock, guard), None
        child.stdin.close()
        if not deferred:    # a deferral's retries make no event each: its episode has one (_tell_deferral)
            _event(db, None, "after_push_resumed", f"push batch {b['id']}: its after_push stopped before it finished "
                                                   f"(a reboot?); running it once more", queued=False)
    finally:
        if guard:
            guard.close()
        lock.close()
    return True


def _note_after_push(p: Project, cfg: dict | None) -> None:
    """Keep AFTER_PUSH_OFF current (written only when it changes): an after_push_failed alert also
    clears once after_push is unset, since no after_push will run to succeed. With the queue off,
    ordinary pushes still run it (tend_receipts)."""
    off = not _after_push_set(p, cfg)
    if bool(p.db.kv(AFTER_PUSH_OFF)) != off:
        p.db.set_kv(AFTER_PUSH_OFF, off)


def _after_push_retry_s(p: Project, cfg: dict | None = None) -> float:
    return _num(_delivery(p, cfg).get("after_push_retry_s"), DEFAULT_RETRY_S, float, RETRY_MIN_S)


def _tell_deferral(p: Project, ep: dict, what: str, ap: dict, now: float, cfg: dict | None = None) -> bool:
    """A deferred after_push (exit 75: the deploy stayed off a busy box) is not a failure: one normal
    after_push_deferred event per deferral episode, never per retry, and one coordinator event once it stays
    open past delivery.after_push_defer_alert_h. `ep` (the receipt, or a batch marker's after_deferred)
    records both. Whether `ep` changed."""
    changed = False
    reason = str(ap.get("reason") or "deploy deferred")
    if not ep.get("deferred_said"):
        _event(p.db, None, "after_push_deferred", f"{reason} (after_push of {what}). The push stands; the deploy "
               f"runs again every {_age_text(_after_push_retry_s(p, cfg))} until the box is free", queued=False)
        ep["deferred_said"] = now
        changed = True
    limit = _num(_delivery(p, cfg).get("after_push_defer_alert_h"), DEFAULT_DEFER_ALERT_H, float, 0) * HOUR_S
    since = float(ep.get("deferred_since") or now)
    if limit and not ep.get("deferred_long_said") and now - since >= limit:
        _event(p.db, None, "after_push_deferred_long", f"after_push of {what} is still deferred after "
               f"{_age_text(now - since)}: {reason}. The push stands and the daemon keeps retrying; nothing failed",
               queued=True)
        ep["deferred_long_said"] = now
        changed = True
    return changed


def _tend_deferred(p: Project, folder: Path, receipt: Path, rid: str, m: dict, now: float) -> bool:
    """An ordinary push's deferred after_push (receipt status deferred): replaced by a newer push of its
    target (reported, never run again), else told once and run again every delivery.after_push_retry_s,
    model-free, until it ends otherwise. The receipt keeps it all, so a daemon restart keeps the retry.
    Whether it was reported."""
    ap = m.get("after_push") if isinstance(m.get("after_push"), dict) else {}
    what = _short_sha(m.get("pushed_sha")) + f" to {m.get('target') or '?'}"
    if newer := _newer_deploy(p, folder, m):
        m.update(status="finished", ended=now, reported=now, after_push={
            **ap, "status": "superseded", "by": newer,
            "tail": f"deferred; {newer}'s after_push deploys a newer push of {m.get('target')}"})
        _event(p.db, None, "after_push_superseded", f"the deferred after_push of {what} will not run again: "
               f"{newer}'s after_push of {m.get('target') or '?'} replaces it", queued=False, severity="low")
        write_json(receipt, m)
        return True
    if _tell_deferral(p, m, what, ap, now):
        write_json(receipt, m)
    due = float(ap.get("ended") or m.get("deferred_since") or 0) + _after_push_retry_s(p)
    if now >= due and not _cycle_held(p, None):
        _rerun_receipt(p, receipt, rid, now)
    return False


def _tend_deferred_batch(p: Project, b: dict, marker: Path, m: dict, cfg: dict | None, alert: Callable,
                         now: float) -> bool:
    """A push batch's deferred after_push, as _tend_deferred: the marker's after_deferred keeps the episode;
    a retry resumes the batch at after_push without spending a resume. Whether it changed anything."""
    ap = m.get("after_push") if isinstance(m.get("after_push"), dict) else {}
    if newer := _newer_deploy(p, p.state / batch.RECEIPTS, {"target": b["target"], "started": b["started"]},
                              batch=b["id"]):
        _run_after_push(p, b, {**m, "after_push": {**ap, "status": "superseded", "by": newer}}, "superseded", alert, now)
        return True
    ep = dict(m.get("after_deferred") or {})
    ep.setdefault("deferred_since", ap.get("ended") or now)
    what = _short_sha(m.get("pushed_sha")) + (f" as {m['version']}" if m.get("version") else "") + f" (batch {b['id']})"
    told = _tell_deferral(p, ep, what, ap, now, cfg)
    if ep != m.get("after_deferred"):
        m = {**m, "after_deferred": ep}
        write_json(marker, m)
    if b["after_push"] != "deferred":   # status reads 'deploy deferred' while it waits (not finalized)
        p.db.x("UPDATE push_batches SET after_push='deferred' WHERE id=? AND after_finalized IS NULL", (b["id"],))
    if now >= float(ap.get("ended") or 0) + _after_push_retry_s(p, cfg) and not _cycle_held(p, cfg):
        return _resume_after_push(p, b, marker, now, free=True, deferred=True) or told
    return told


def tend_receipts(p: Project, alert: Callable = lambda *a, **k: None, now: float | None = None) -> list[str]:
    """The tick's step for the after_push of ordinary and detached pushes (batch.after_ordinary_push):
    each receipt that ended, or whose process died in it (its lock is free while it reads running),
    becomes one event, and a failure also an after_push_failed alert; then it is marked reported.
    Reported receipts older than push.KEEP_S go. Returns the ids it reported."""
    now = time.time() if now is None else now
    folder = p.state / batch.RECEIPTS
    done = []
    for receipt in sorted(folder.glob("*.json")) if folder.is_dir() else []:
        m = read_dict(receipt)
        if not m:
            continue
        if m.get("reported"):
            if now - float(m.get("reported") or now) > push.KEEP_S:
                receipt.unlink(missing_ok=True)
            continue
        rid = str(m.get("id") or receipt.stem)
        if m.get("status") == "deferred":    # not a failure: retried until it ends otherwise or is replaced
            if _tend_deferred(p, folder, receipt, rid, m, now):
                done.append(rid)
            continue
        if m.get("status") == "rerun" and float(m.get("rerun_at") or 0) <= now - RERUN_START_S \
                and int(m.get("tries") or 0) >= MAX_RESUMES:
            m["status"] = "running"     # its rerun never got going: reported below as stopped
            write_json(receipt, m)
        cut = m.get("status") == "running" and locks.any_free([batch._after_lock(p, rid)]) \
            and read_dict(receipt).get("status") == "running"    # read after the lock: the outcome is written before it goes
        if cut and (newer := _newer_deploy(p, folder, m)):
            m = read_dict(receipt)     # a newer deploy of the same branch replaced it: recorded, never run again
            m.update(status="finished", ended=now, after_push={
                "status": "superseded", "exit": None, "started": m.get("started"), "by": newer,
                "tail": f"stopped before it finished; {newer}'s after_push deploys a newer push of {m.get('target')}"})
            _event(p.db, None, "after_push_superseded", f"after_push of {_short_sha(m.get('pushed_sha'))} stopped before "
                   f"it finished; {newer}'s newer after_push of {m.get('target') or '?'} replaces it", queued=False)
            m["reported"] = now
            write_json(receipt, m)
            done.append(rid)
            continue
        if m.get("status") in ("held", "rerun") or (cut and int(m.get("tries") or 0) < MAX_RESUMES):
            _rerun_receipt(p, receipt, rid, now)      # held for a power cycle, or killed or cut by a reboot: once
            continue
        if m.get("status") == "running":
            if not cut:
                continue
            m = read_dict(receipt)
            if m.get("status") == "running":
                m.update(status="finished", ended=now, after_push={
                    "status": "killed", "exit": None, "started": m.get("started"),
                    "tail": "the process ended before after_push finished (killed, crashed or rebooted)"
                            + (", and so did its one rerun" if int(m.get("tries") or 0) else "")})
        ap = m.get("after_push") if isinstance(m.get("after_push"), dict) else {}
        status = str(ap.get("status") or "failed")
        what = _short_sha(m.get("pushed_sha")) + f" to {m.get('target') or '?'}" + (
            f" (task #{m['task']})" if m.get("task") else "")
        if status == "ok" and m.get("deferred_since"):    # the one closing event of a deferral episode
            _event(p.db, None, "after_push_ok", f"deploy done after deferral: after_push of {what} succeeded, "
                   f"{_age_text(max(0.0, now - float(m['deferred_since'])))} after it was first deferred",
                   queued=False, severity="low")
            p.db.set_kv(AFTER_PUSH_OK, max(now, time.time()))
        elif status == "ok":
            took = float(ap.get("ended") or 0) - float(ap.get("started") or 0)
            _event(p.db, None, "after_push_ok", f"after_push of {what} succeeded"
                                                + (f" in {took:.0f} s" if took > 0 else ""), queued=False)
            p.db.set_kv(AFTER_PUSH_OK, max(now, time.time()))   # after an alert an older receipt raised this tick
        elif status != "skipped":
            how = {"failed": f"failed (exit {ap.get('exit')})", "timeout": "timed out",
                   "killed": "stopped before it finished"}.get(status, status)
            if ap.get("cmd") and status != "killed":
                how += f" in `{ap['cmd']}`"
            text = f"after_push of {what} {how}. The push stands. Receipt: {receipt}"
            _event(p.db, None, "after_push_failed", f"{text}\n{_tail_of(m, ap)}", queued=True, severity="high")
            if not (status == "failed" and _deploy_alerted(p, m, ap)):
                alert("after_push_failed", text, severity="high")
        m["reported"] = now
        write_json(receipt, m)
        done.append(rid)
    return done


def _newer_deploy(p: Project, folder: Path, m: dict, batch: str | None = None) -> str:
    """What replaced the stopped after_push of receipt `m`: a newer ordinary push's after_push of the same
    target that has started (its receipt, unless held), or a push batch that pushed to it since; else ""."""
    target, started = m.get("target"), float(m.get("started") or 0)
    if not target or not started:
        return ""
    for other in sorted(folder.glob("*.json"), reverse=True):
        o = read_dict(other)
        if o and o.get("id") != m.get("id") and o.get("target") == target and o.get("status") != "held" \
                and float(o.get("started") or 0) > started:
            return f"push {_short_sha(o.get('pushed_sha'))}"
    try:
        row = p.db.one("SELECT id FROM push_batches WHERE target=? AND outcome='pushed' AND COALESCE(ended, started)>? "
                       "AND id IS NOT ? ORDER BY started DESC LIMIT 1", (target, started, batch))
    except Exception:
        row = None
    return f"push batch {row['id']}" if row else ""


def _rerun_receipt(p: Project, receipt: Path, rid: str, now: float) -> None:
    """An ordinary push's after_push that waited for a power-cycle notice (no resume spent) or that a reboot
    cut short (once, MAX_RESUMES): run it again, detached (batch.rerun_receipt), once no notice holds."""
    m = read_dict(receipt)
    if _cycle_held(p, None):
        return
    if m.get("status") == "rerun" and float(m.get("rerun_at") or 0) > now - RERUN_START_S:
        return          # its process is starting (or another tick started it): not twice
    deferred = m.get("status") == "deferred"
    if m.get("status") in ("running", "rerun"):
        m["tries"] = int(m.get("tries") or 0) + 1
        why = "a reboot cut it short" if m.get("boot") and not runner.same_boot(m.get("boot")) else \
            "its process was killed before it finished"
    else:
        why = "the power-cycle notice it waited for is gone" if m.get("status") == "held" else "its rerun did not start"
    m.update(status="rerun", rerun_at=now)
    if deferred:
        m.pop("after_push", None)    # the retry records its own outcome (batch.record_after)
    write_json(receipt, m)
    try:
        with open(receipt.with_suffix(".log"), "ab") as out:
            # own session: the rerun deploy outlives this tick, like the after_push run it replaces
            subprocess.Popen(batch.rerun_argv(p, receipt), cwd=str(p.root), stdin=subprocess.DEVNULL,
                             stdout=out, stderr=out, start_new_session=True,
                             env={**os.environ, "PYTHONPATH": str(Path(__file__).resolve().parents[1]),
                                  "TTP_PROJECT": str(p.base)})
    except OSError as e:
        _event(p.db, None, "after_push_failed", f"after_push of {_short_sha(m.get('pushed_sha'))} could not run again: "
                                                f"{e}", queued=True, severity="high")
        return
    if not deferred:    # a deferral's retries make no event each: its episode has one (_tell_deferral)
        _event(p.db, None, "after_push_resumed", f"after_push of {_short_sha(m.get('pushed_sha'))}: running it again "
                                                 f"({why})", queued=False)


def finalize(p: Project, cfg: dict | None = None, alert: Callable = lambda *a, **k: None,
             now: float | None = None, only: set[str] | None = None) -> list[str]:
    """The tick's finalize step (also while paused), idempotent: for each batch not yet finalized
    (of `only`, when given), read its marker and apply what it says. Returns the ids of the batches
    it changed."""
    db = p.db
    changed = []
    for b in db.q("SELECT * FROM push_batches WHERE after_finalized IS NULL ORDER BY started"):
        if only is not None and b["id"] not in only:
            continue
        now_ = time.time() if now is None else now
        _reap_child(b["id"])
        marker = Path(b["marker"])
        live, m = alive(marker)
        if b["finalized"] is None:
            if not live and not m.get("outcome") and isinstance(m.get("pushing"), dict):
                m = _recover_batch(p, b, marker, m, now_)
                if m is None:
                    continue
            if m.get("outcome") and (m.get("tip") or m["outcome"] in CLEAN_OUTCOMES):
                _reached(db)            # the batch read the target: its remote answers
            if m.get("outcome") and m.get("outcome") != "error":
                _apply(p, b, m, alert, now_)
            elif live:
                continue
            else:
                why = (f"failed: {str(m.get('message') or '')[:300]}" if m.get("outcome") == "error"
                       else f"ended while pushing {_short_sha(m['unverified'])} (a reboot, a kill or a crash), and "
                            f"{b['target']} could not be read for {RECOVER_S // MIN_S} min to tell whether it landed. "
                            f"If it did, the next batch finds the approvals on the branch, but no after_push "
                            f"ran for it" if m.get("unverified")
                       else "ended before writing an outcome (a reboot, a kill or a crash)" if m
                       else "lost its marker")
                # Only a batch that wrote nothing it could not finish: an unverified push still needs
                # the coordinator, reboot or not, and an error is the batch's own.
                cut = (_reboot_in(p, float(b["started"]), now_) if m and not m.get("unverified")
                       and m.get("outcome") != "error" else None)
                _died(p, b, m, alert, why, now_, queued=bool(m.get("unverified")), rebooted=cut,
                      upgraded=str(m.get("upgraded") or "") if m.get("outcome") == "error" else "")
                changed.append(b["id"])
                continue
            changed.append(b["id"])
            b = db.one("SELECT * FROM push_batches WHERE id=?", (b["id"],))
            if b["after_finalized"] is not None:
                continue
        ap = m.get("after_push") if isinstance(m.get("after_push"), dict) else {}
        if ap.get("status") == "deferred" and not live:   # retried, not finalized (_tend_deferred_batch)
            if _tend_deferred_batch(p, b, marker, m, cfg, alert, now_) and b["id"] not in changed:
                changed.append(b["id"])
            continue
        status = ap.get("status") if ap.get("status") in AFTER_STATES else None
        if m.get("phase") == "finished" or (status and not live):
            _run_after_push(p, b, m, status or "skipped", alert, now_)
        elif live:
            continue
        elif m.get("outcome") != "pushed" or not _after_push_set(p, cfg):
            _run_after_push(p, b, m, "skipped", alert, now_)   # nothing to deploy
        elif why := _cycle_held(p, cfg):     # busy, not a try: resumed once the notice is gone
            if not m.get("held_said"):
                _event(db, None, "after_push_held", f"push batch {b['id']}: its after_push waits: {why}",
                       queued=False)
                write_json(marker, {**m, "held_said": now_})
            continue
        elif m.get("after_held") or int(b["after_tries"] or 0) < MAX_RESUMES:
            if _resume_after_push(p, b, marker, now_, free=bool(m.get("after_held"))):
                changed.append(b["id"])
            continue
        else:
            _run_after_push(p, b, {**m, "after_push": {**ap, "status": "killed"}}, "killed", alert, now_)
        if b["id"] not in changed:
            changed.append(b["id"])
    return changed


def prune_refs(p: Project) -> int:
    """Delete the pin of each row that is pushed, landed, cancelled or otherwise settled once its
    task is finished, and pins without a row (an approval that rolled back). A conflict, check
    failure or refusal keeps its pin while its task is open. A pushed or landed row's head is kept
    under LANDED_REF for LANDED_DAYS first, so a replay (bench prep) can still rebuild where its
    change started after its branch is gone. Model-free resolutions' pins go with their finished
    reviews."""
    db = p.db
    if not db.one("SELECT id FROM push_queue LIMIT 1"):
        return 0
    refs = _git(p, "for-each-ref", "--format=%(refname)", REF_PREFIX)
    gone, cut = 0, time.time() - LANDED_DAYS * DAY_S
    for ref in refs.stdout.split() if refs.returncode == 0 else []:
        tail = ref[len(REF_PREFIX):]
        row = db.one("SELECT q.status, q.updated, t.status AS task_status FROM push_queue q LEFT JOIN tasks t ON t.id=q.task "
                     "WHERE q.id=?", (int(tail),)) if tail.isdigit() else None
        if row and (row["status"] in ("approved", "batched") or row["task_status"] not in (*TERMINAL_TASK_STATES, None)):
            continue
        # a landed head moves to its own ref first (git gc keeps every ref), so it stays readable
        if row and row["status"] in ("pushed", "landed") and (row["updated"] or 0) > cut and _git(
                p, "update-ref", LANDED_REF + tail, ref).returncode != 0:
            continue
        if _git(p, "update-ref", "-d", ref).returncode == 0:
            gone += 1
    # a kept landed head goes LANDED_DAYS after its row settled, or with its row
    refs = _git(p, "for-each-ref", "--format=%(refname)", LANDED_REF)
    for ref in refs.stdout.split() if refs.returncode == 0 else []:
        tail = ref[len(LANDED_REF):]
        row = db.one("SELECT updated FROM push_queue WHERE id=?", (int(tail),)) if tail.isdigit() else None
        if row and (row["updated"] or 0) > cut:
            continue
        if _git(p, "update-ref", "-d", ref).returncode == 0:
            gone += 1
    # A model-free conflict resolution's pin (conflictfix.RESOLVED_REF) goes once its review is finished:
    # a head it approved is pinned by its row by then.
    refs = _git(p, "for-each-ref", "--format=%(refname)", conflictfix.RESOLVED_REF)
    for ref in refs.stdout.split() if refs.returncode == 0 else []:
        tail = ref[len(conflictfix.RESOLVED_REF):]
        task = db.task(int(tail)) if tail.isdigit() else None
        if task and task["status"] not in TERMINAL_TASK_STATES:
            continue
        if _git(p, "update-ref", "-d", ref).returncode == 0:
            gone += 1
    return gone


def tend(p: Project, cfg: dict | None = None, alert: Callable = lambda *a, **k: None,
         may_requeue: bool = True) -> list[str]:
    """The tick's first-loop step: withdraw approvals whose review moved on, send reviews back when
    the queue was turned off (not while the settings cannot be read: `may_requeue` False), and
    finalize batches; the notes a self-landed code task fixes are recorded after that
    (tend_own_resolves), so a slow or failing scan never delays or skips a finalization.
    Cheap while the queue is empty."""
    for bid in list(_children):
        _reap_child(bid)
    db = p.db
    if may_requeue:
        _note_after_push(p, cfg)
    changed: list[str] = []
    if db.one("SELECT id FROM push_queue WHERE status IN ('approved','batched','held') LIMIT 1") or db.one(
            "SELECT id FROM push_batches WHERE after_finalized IS NULL LIMIT 1") or db.kv(scopehold.KV):
        cancel_orphans(p)
        if may_requeue:
            queue_off(p, cfg)
        changed = finalize(p, cfg, alert)
        check_landing(p, cfg, alert)
        tend_scope_holds(p, cfg)
    try:
        tend_own_resolves(p)   # after the batch work: a slow or failing scan never delays it
    except subprocess.TimeoutExpired:
        pass   # a spent git budget defers the scan to the next tick (the kv mark is not set)
    except Exception as e:   # a failure is an event, never a skipped batch finalization
        _event(p.db, None, "upstream_resolve_failed", f"recording the notes a self-landed task fixes "
                                                      f"failed: {e}", queued=True)
    return changed


def check_landing(p: Project, cfg: dict | None = None, alert: Callable = lambda *a, **k: None,
                  now: float | None = None) -> bool:
    """Raise LANDING_ALERT (high) once per stall: approvals have waited delivery.push_landing_alert_h
    (0 = off) since the last landing on the push branch and at least two batches tried them. It
    counts the batches and how many a reboot cut short; alerts.holds clears it once a batch lands.
    Returns whether it alerted now."""
    now = time.time() if now is None else now
    db = p.db
    hours = _num(_delivery(p, cfg).get("push_landing_alert_h"), DEFAULT_LANDING_ALERT_H, float, 0)
    oldest = db.one("SELECT MIN(created) AS t FROM push_queue WHERE status IN ('approved','batched')")
    if hours <= 0 or not oldest or oldest["t"] is None:
        return False
    paused = db.paused_resources()
    tgt = target(p)
    if "push" in paused or (tgt and push.lock_name(*tgt) in paused):
        return False   # paused: the queue is not retrying
    marks = ",".join("?" * len(LANDED_OUTCOMES))
    landed = db.one(f"SELECT MAX(finalized) AS t FROM push_batches WHERE outcome IN ({marks})", LANDED_OUTCOMES)
    since = max(float(oldest["t"]), float(landed["t"] or 0) if landed else 0.0)
    if now - since < hours * HOUR_S:
        return False
    tries = db.q("SELECT outcome FROM push_batches WHERE started>=? AND finalized IS NOT NULL", (since,))
    st = _queue_state(db)
    if len(tries) < 2 or float(st.get("landing_told") or 0) >= since:
        return False
    st["landing_told"] = now
    db.set_kv(KV, st)
    cut = sum(1 for r in tries if r["outcome"] == "rebooted")
    alert(LANDING_ALERT, f"Nothing has landed on {'/'.join(tgt) if tgt else 'the push branch'} for "
                         f"{(now - since) / HOUR_S:.1f} h although approvals wait: {len(tries)} push batch"
                         f"{'es' if len(tries) != 1 else ''} tried, {cut} of them cut short by a host reboot. "
                         f"The queue keeps retrying; this clears once a batch lands.", severity="high")
    return True


def no_batch_holds(p: Project, cfg: dict | None = None, now: float | None = None) -> list[str]:
    """What keeps a batch from starting while approvals wait (check_no_batch): the push lock's holders
    (a detached single push), a tt-project upgrade in flight, a checks host env fault, the batch window
    or due's other reason; or that a batch is due and the start step has not taken it."""
    now = time.time() if now is None else now
    rows, why = due(p, now=now, cfg=cfg)
    out = []
    if tgt := target(p):
        paths = list(push.lock_paths(p, *tgt)) + sorted((p.state / "locks").glob("push:run-*.lock"))
        if who := locks.holders_now(paths, p):
            out.append("the push lock is held by " + "; ".join(who[:3]))
    if release._taken(release.upgrade_lock(p)):
        out.append("a tt-project upgrade is in flight")
    env = envfault.held(p, now)
    if env:
        out.append(f"a checks host env fault: {env}")
    if rows:
        out.append(f"a batch is due ({why}) but the start step has not taken it: the push remote may be "
                   f"unreachable or the daemon's tick may not reach its start step")
    elif why == "waiting for more approvals":
        window = _num(_delivery(p, cfg).get("push_batch_s"), DEFAULT_BATCH_S, float, 0)
        out.append(f"the batch window (delivery.push_batch_s, {window:.0f} s) waits for more approvals")
    elif why and why != env and not (out and why == "another push holds its turn"):
        out.append(why)
    return out or ["no hold found"]


def check_no_batch(p: Project, cfg: dict | None = None, alert: Callable = lambda *a, **k: None,
                   now: float | None = None) -> bool:
    """Raise NO_BATCH_ALERT once per stall: approvals have waited NO_BATCH_S, since the later of
    their approval, the last batch that freed the queue and the end of a pause of the push resource
    (db.last_pause_removal), and no batch runs. The daemon runs this right after its start step
    (Daemon.start_pushes), so a batch due this very tick has started and what remains is a real
    stall; a pause that still holds keeps it quiet (the pause shows in status). It names what holds
    the batch (no_batch_holds) and queues one event for the coordinator; alerts.holds clears it
    once a batch starts or no approval waits. Returns whether it alerted now."""
    now = time.time() if now is None else now
    db = p.db
    st = _queue_state(db)
    oldest = db.one("SELECT MIN(created) AS t FROM push_queue WHERE status='approved'")
    stalled = (enabled(p, cfg) and oldest and oldest["t"] is not None
               and not db.one("SELECT id FROM push_batches WHERE after_finalized IS NULL LIMIT 1"))
    if not stalled:
        if st.pop("no_batch", None) is not None:
            db.set_kv(KV, st)
        return False
    stall = st.get("no_batch") or {}
    if stall.get("alerted"):
        return False
    paused = db.paused_resources()
    tgt = target(p)
    names = ("push",) + ((push.lock_name(*tgt),) if tgt else ())
    if any(name in paused for name in names):
        return False
    last = db.one("SELECT MAX(COALESCE(after_finalized, finalized, ended, started)) AS t FROM push_batches")
    since = max(float(oldest["t"]), float(last["t"] or 0) if last else 0.0)
    if now - since >= NO_BATCH_S:   # a pause that held the queue back is no wait on the queue
        gone = db.last_pause_removal(names, float(oldest["t"]))
        since = max(since, gone[0] if gone else 0.0)
    if now - since < NO_BATCH_S:
        return False
    holds = no_batch_holds(p, cfg, now)
    n = db.one("SELECT COUNT(*) AS n FROM push_queue WHERE status='approved'")["n"]
    text = (f"{n} approved change{'s' if n != 1 else ''} {'have' if n != 1 else 'has'} waited "
            f"{(now - since) / MIN_S:.0f} min and no push batch runs. What holds it: {'; '.join(holds)}. "
            f"This clears once a batch starts.")
    st["no_batch"] = {"alerted": True, "since": since, "at": now, "holds": holds}
    db.set_kv(KV, st)
    alert(NO_BATCH_ALERT, text, severity="normal")
    _event(db, None, NO_BATCH_ALERT, text, queued=True)
    return True


# reading ------------------------------------------------------------------------------------------
def pushed_heads(db, since: float = 0) -> set[str]:
    """Heads the queue pushed or landed (approved after `since`): work that is on the push branch."""
    return {r["head"] for r in db.q("SELECT head FROM push_queue WHERE status IN ('pushed','landed') AND created>=?",
                                    (since,))}


def landing_times(db, since: float) -> dict:
    """Approval to landed per queue entry that landed since `since`: from its row's approval (created)
    to the end of the batch that pushed or landed it (its row's last update without one). {"n", "median_s",
    "p90_s"}, the p90 by nearest rank; the times are None with no entry."""
    rows = db.q("SELECT q.created, COALESCE(b.ended, q.updated) at_ FROM push_queue q LEFT JOIN push_batches b "
                "ON b.id=q.batch WHERE q.status IN ('pushed','landed') AND COALESCE(b.ended, q.updated)>=?",
                (since,))
    secs = sorted(max(0.0, float(r["at_"]) - float(r["created"])) for r in rows)
    n = len(secs)
    if not n:
        return {"n": 0, "median_s": None, "p90_s": None}
    mid = secs[n // 2] if n % 2 else (secs[n // 2 - 1] + secs[n // 2]) / 2
    return {"n": n, "median_s": mid, "p90_s": secs[max(0, -(-9 * n // 10) - 1)]}


def conflict_stats(db, since: float) -> dict:
    """How the queue's entries that a batch settled since `since` fared with conflicts: entries,
    those that conflicted, those the batch resolved itself (their detail names what it "settled"),
    those sent back for a new rebase and review, and both rates in whole percents."""
    rows = db.q("SELECT status, detail FROM push_queue WHERE updated>=? AND status IN "
                "('pushed','landed','conflict','check_failed','refused')", (since,))
    auto = back = 0
    for r in rows:
        try:
            d = json.loads(r["detail"]) if r["detail"] else {}
        except ValueError:
            d = {}
        d = d if isinstance(d, dict) else {}
        files = d.get("files") or []
        if r["status"] == "conflict" and files and str(files[0]).startswith("(the rebase"):
            continue  # the rebase stopped or did not finish: not a conflict, as in Batch.conflicts()
        auto += bool(d.get("settled") and r["status"] != "conflict")   # sent back: not resolved
        back += r["status"] == "conflict"
    n = len(rows)
    return {"entries": n, "conflicted": back + auto, "auto_resolved": auto, "sent_back": back,
            "conflict_pct": round(PCT * (back + auto) / n) if n else 0, "sent_back_pct": round(PCT * back / n) if n else 0}


def _ancestor(p: Project, a: str, b: str) -> bool | None:
    """Whether commit `a` is an ancestor of `b`, cached; None when git cannot tell in STACK_GIT_S."""
    if (a, b) in _anc_seen:
        return _anc_seen[(a, b)]
    try:
        r = _git(p, "merge-base", "--is-ancestor", a, b, timeout=STACK_GIT_S)
    except (OSError, subprocess.SubprocessError):
        return None
    if r.returncode not in (0, 1):
        return False   # a commit not here (yet): not counted, asked again next time
    if len(_anc_seen) > ANC_MEMO_MAX:
        _anc_seen.clear()
    _anc_seen[(a, b)] = r.returncode == 0
    return _anc_seen[(a, b)]


def stack_depth(p: Project, rows: list[dict]) -> int:
    """The longest chain of `rows` (open push queue rows, by id) whose head contains an earlier
    row's head: 1 when none stacks, 0 for no rows. Only the newest STACK_ROWS rows are read, and a
    git call that times out ends the count with what it has."""
    rows = sorted((r for r in rows if r.get("head")), key=lambda r: r["id"])[-STACK_ROWS:]
    depth: dict[int, int] = {}
    for i, r in enumerate(rows):
        depth[r["id"]] = 1
        for e in rows[:i]:
            if e["head"] == r["head"] or depth[e["id"]] < depth[r["id"]]:
                continue
            got = _ancestor(p, e["head"], r["head"])
            if got is None:
                return max(depth.values())
            if got:
                depth[r["id"]] = depth[e["id"]] + 1
    return max(depth.values(), default=0)


def summary(p: Project, now: float | None = None, last: int = SUMMARY_LAST, db=None) -> dict:
    """The queue for status displays: approved rows with their ages, the live batch's phase and
    age, and the last batches with outcome, sha, version and after_push; model-free numbers: the oldest
    row approved and not landed, the stack depth (stack_depth) and the batches that landed in RATE_S.
    `db` is the caller's connection (the web app's threads each have their own); default p.db."""
    now = time.time() if now is None else now
    db = db or p.db
    approved = [{"id": r["id"], "task": r["task"], "branch": r["branch"], "head": r["head"], "target": r["target"],
                 "tries": r["tries"], "age_s": round(now - r["created"], 1)}
                for r in db.q("SELECT * FROM push_queue WHERE status='approved' ORDER BY id")]
    held = [{"id": r["id"], "task": r["task"], "branch": r["branch"], "scope": _detail(r).get("scope"),
             "age_s": round(now - r["updated"], 1)}
            for r in db.q("SELECT * FROM push_queue WHERE status='held' ORDER BY id")]
    live = None
    b = db.one("SELECT * FROM push_batches WHERE after_finalized IS NULL ORDER BY started DESC LIMIT 1")
    if b:
        m = read_dict(Path(b["marker"]))
        live = {"id": b["id"], "target": b["target"], "age_s": round(now - b["started"], 1),
                "phase": m.get("phase") or ("after_push" if b["finalized"] else "push"),
                "rows": db.one("SELECT COUNT(*) n FROM push_queue WHERE batch=?", (b["id"],))["n"]}
    batches = [{k: r[k] for k in ("id", "target", "outcome", "pushed_sha", "version", "after_push", "started", "ended",
                                  "check_runs", "check_s", "check_cpu_s")}
               for r in db.q("SELECT * FROM push_batches WHERE finalized IS NOT NULL ORDER BY started DESC LIMIT ?",
                             (last,))]
    for x in batches:
        x["reach"] = _batch_reach(db, x["id"]) if x["outcome"] in ("pushed", "landed") else None
        x["landing"] = (push.landing(x["pushed_sha"], x["target"], x["reach"], x["version"]) if x["pushed_sha"] and
                        x["outcome"] == "pushed" else f"already on {x['target']}{push.reach_words(x['reach'])}"
                        if x["outcome"] == "landed" else None)
    pushed = db.one("SELECT id, target, pushed_sha, version, ended, after_push FROM push_batches WHERE outcome='pushed' "
                    "AND pushed_sha IS NOT NULL ORDER BY started DESC LIMIT 1")
    known = {x["id"]: x["reach"] for x in batches}
    if pushed:
        pushed["reach"] = known[pushed["id"]] if pushed["id"] in known else _batch_reach(db, pushed["id"])
    st = _queue_state(db)
    open_ = db.q(f"SELECT id, head, created FROM push_queue WHERE status IN ({','.join('?' * len(OPEN_ROWS))}) "
                 "ORDER BY id", OPEN_ROWS)
    landed = db.one(f"SELECT COUNT(*) n FROM push_batches WHERE outcome IN ({','.join('?' * len(LANDED_OUTCOMES))}) "
                    "AND ended>=?", (*LANDED_OUTCOMES, now - RATE_S))["n"]
    return {"on": enabled(p), "approved": approved, "held": held, "live": live, "last": batches, "last_pushed": pushed,
            "oldest_open_s": round(now - min(r["created"] for r in open_), 1) if open_ else None,
            "stack_depth": stack_depth(p, open_), "landed_24h": landed, "landings_per_h": round(landed * HOUR_S / RATE_S, 2),
            "backoff_until": st.get("backoff_until"), "bad_tip": st.get("bad_tip"), "deaths": int(st.get("deaths") or 0),
            "conflicts": conflict_stats(db, now - STATS_S), "conflict_fixes": conflictfix.stats(db, now - DAY_S)}


# What a live batch is doing, a finished batch's outcome and its after_push, in words for the user.
PHASE_WORDS = {"push": "checking", "after_push": "deploying", "finished": "finishing"}
OUTCOME_WORDS = {"pushed": "pushed", "landed": "already on the branch", "nothing": "nothing to push",
                 "conflict": "conflicted", "tip_failed": "the branch tip fails its checks", "moved": "the branch kept moving",
                 "busy": "another push held the branch", "rejected": "rejected by the remote", "refused": "refused",
                 "died": "ended before finishing", "rebooted": "cut short by a reboot", "error": "failed",
                 "yielded": "stopped for an urgent approval", "stopped": "stopped by request (ttp push --stop-batch)",
                 "retargeted": "stopped: delivery.push_branch changed",
                 "script_torn": "held: a script outside the change was rewritten as its check ran",
                 "setup_fault": "held: a check failed before any test ran (setup or pool)"}
AFTER_WORDS = {"ok": "deploy ok", "failed": "deploy failed", "timeout": "deploy timed out",
               "killed": "deploy cut short", "skipped": "no deploy", "deferred": "deploy deferred",
               "superseded": "deploy superseded"}


def _age_text(s: float) -> str:
    s = max(float(s), 0.0)
    return (f"{int(s // MIN_S)} min" if s < AGE_MIN_UNTIL_S else f"{s / HOUR_S:.0f} h" if s < AGE_H_UNTIL_S
            else f"{s / DAY_S:.0f} days")


def queue_shown(p: Project, db=None) -> bool:
    """The queue appears in status displays: it is on, or it has rows from before it was turned off."""
    db = db or p.db
    return enabled(p) or bool(db.one("SELECT 1 FROM push_queue LIMIT 1") or db.one("SELECT 1 FROM push_batches LIMIT 1"))


def _next_try(p: Project, sm: dict, bad: dict, last: dict | None, now: float, db=None) -> tuple[float, str]:
    """(when, why) the latest of due's clock holds on the waiting approvals of summary `sm` ends: the
    backoff after a batch that died, the gap after one that did not end clean, the hold on a failing tip
    every one was tried on; (0, "") when none holds."""
    d = _delivery(p)
    out = [(float(sm.get("backoff_until") or 0), "backing off after a batch that died")]
    if last and last["outcome"] not in CLEAN_OUTCOMES:
        gap, key = _gap_for(d, last)
        out.append((now + _gap_left(db or p.db, now, gap), f"the last batch did not end clean (delivery.{key})"))
    if bad.get("tip") and {a["id"] for a in sm["approved"]} <= set(bad.get("tried") or []):
        out.append((_bad_until(bad, _bad_tip_retry_s(d)),
                    f"every approval waiting was tried on the failing tip {_short_sha(bad['tip'])}"))
    return max(out, key=lambda w: w[0])


def status_line(p: Project, now: float | None = None, sm: dict | None = None, db=None) -> str | None:
    """`ttp status`'s one line about the queue (None when it is not shown): what waits, the live batch,
    the last push and its deploy, then how old the oldest unlanded approval is (when a batched or held
    one is older than every approved one), how deep changes stack and how many batches landed in 24 h. Plain facts; the daemon acts on all of it, so it names no command."""
    if not queue_shown(p, db):
        return None
    now = time.time() if now is None else now
    sm = sm or summary(p, now, db=db)
    parts = []
    n = len(sm["approved"])
    if n:
        parts.append(f"{n} approved (oldest {_age_text(max(a['age_s'] for a in sm['approved']))})")
    live = sm["live"]
    if live:
        k = live["rows"]
        parts.append(f"batch {PHASE_WORDS.get(live['phase'], live['phase'])} since {_age_text(live['age_s'])} "
                     f"({k} change{'s' if k != 1 else ''})")
    if held := sm.get("held"):
        scopes = ", ".join(f"`{x}`" for x in dict.fromkeys(h["scope"] or "?" for h in held))
        parts.append(f"{len(held)} held for the token scope {scopes}")
    if not n and not live and not held:
        parts.append("empty")
    oldest = sm.get("oldest_open_s")
    if oldest is not None and (not n or oldest > max(a["age_s"] for a in sm["approved"])):
        parts.append(f"oldest not landed {_age_text(oldest)}")   # a batched or held row older than every approved one
    if (sm.get("stack_depth") or 0) > 1:
        parts.append(f"stacked {sm['stack_depth']} deep")
    last = sm["last"][0] if sm["last"] else None
    if last and last["outcome"] != "pushed" and not (live and live["id"] == last["id"]):
        parts.append(f"last batch {OUTCOME_WORDS.get(last['outcome'], last['outcome'])} "
                     f"{_age_text(now - (last['ended'] or last['started']))} ago")
    bad = sm.get("bad_tip") or {}
    if int(bad.get("fails") or 0) >= TIP_FAILS:
        parts.append(f"the branch tip {_short_sha(bad['tip'])} fails its own checks"
                     + ("" if n or live else "; no try until an approval arrives"))
    if n and not live and (wait := _next_try(p, sm, bad, last, now, db))[0] > now:
        parts.append(f"next try {timefmt.short(wait[0], p, now)}: {wait[1]}")
    lp = sm.get("last_pushed")
    if lp:
        parts.append("last " + push.landing(lp["pushed_sha"], lp.get("target") or "", None, lp["version"])
                     + (f" {_age_text(now - lp['ended'])} ago" if lp["ended"] else "") + push.reach_words(lp.get("reach")))
        if lp["after_push"] in AFTER_WORDS and lp["after_push"] != "skipped":
            parts.append(AFTER_WORDS[lp["after_push"]])   # while it deploys, the live part says so
    stall = (_queue_state(db or p.db).get("no_batch") or {}) if n and not live else {}
    if stall.get("alerted"):   # check_no_batch: approvals wait and no batch runs
        parts.append(f"no batch for {_age_text(now - float(stall.get('since') or now))}: "
                     + "; ".join(stall.get("holds") or []))
    if got := sm.get("landed_24h"):
        parts.append(f"{got} batch{'es' if got != 1 else ''} landed in 24 h ({sm['landings_per_h']:g}/h)")
    return "push queue" + ("" if sm["on"] else " (off)") + ": " + " · ".join(parts)


def queue_entries(p: Project, sm: dict, now: float, limit: int = ENTRIES_LIMIT, db=None) -> list[dict]:
    """The rows still in the queue and those of the batches in `sm` (a summary), newest first."""
    ids = [b["id"] for b in sm["last"]] + ([sm["live"]["id"]] if sm["live"] else [])
    rows = (db or p.db).q("SELECT q.*, t.title FROM push_queue q LEFT JOIN tasks t ON t.id=q.task WHERE q.status IN "
                  f"('approved','batched','held') OR q.batch IN ({','.join('?' * len(ids)) or 'NULL'}) "
                  "ORDER BY q.id DESC LIMIT ?", (*ids, limit))
    return [{"id": r["id"], "task": r["task"], "title": r["title"], "branch": r["branch"], "head": _short_sha(r["head"]),
             "status": r["status"], "batch": r["batch"], "tries": r["tries"], "age_s": round(now - r["created"], 1),
             "pushed_sha": _short_sha(r["pushed_sha"]) if r["pushed_sha"] else None, "version": r["version"]}
            for r in rows]


def web(p: Project, db=None, now: float | None = None) -> dict | None:
    """The web app's push queue card (None when it is not shown): the summary, the status line and
    the entries, read through the caller's connection `db`."""
    if not queue_shown(p, db):
        return None
    now = time.time() if now is None else now
    sm = summary(p, now, last=QUEUE_TEXT_LAST, db=db)
    return {**sm, "line": status_line(p, now, sm, db), "entries": queue_entries(p, sm, now, db=db)}


def queue_text(p: Project, now: float | None = None, last: int = QUEUE_TEXT_LAST) -> str:
    """`ttp push --queue`: the open entries and the recent ones, then the last batches."""
    now = time.time() if now is None else now
    sm = summary(p, now, last=last)
    lines = [status_line(p, now, sm) or "push queue: off, nothing queued yet"]
    rows = queue_entries(p, sm, now)
    lines.append("entries:" if rows else "entries: none")
    for r in rows:
        lines.append(f"  #{r['task']} {r['branch'] or '?'} {r['head']} {r['status']}"
                     + (f" (try {r['tries'] + 1})" if r["tries"] and r["status"] == "approved" else "")
                     + (f" in {r['batch']}" if r["batch"] and r["status"] != "approved" else "")
                     + f", {_age_text(r['age_s'])} old" + (f": {r['title']}" if r["title"] else ""))
    c = sm["conflicts"]
    if c["entries"]:
        lines.append(f"last {STATS_S // DAY_S} days: {c['entries']} entr{'ies' if c['entries'] != 1 else 'y'} done, "
                     f"{c['conflicted']} conflicted ({c['conflict_pct']}%), {c['auto_resolved']} resolved in the batch, "
                     f"{c['sent_back']} sent back ({c['sent_back_pct']}%)")
    f = sm.get("conflict_fixes") or {}
    if f.get("fixes"):
        lines.append(f"last 24 h: {f['fixes']} conflict fix{'es' if f['fixes'] != 1 else ''}, ${f['usd']:.2f} "
                     f"(${f['usd_per_fix']:.2f} each); {f['light']} light (${f['light_usd']:.2f}), "
                     f"{f['other']} other (${f['other_usd']:.2f})")
    lv = sm["live"]
    lines.append("batches, newest first:" if sm["last"] or lv else "batches: none yet")
    if lv and lv["id"] not in [b["id"] for b in sm["last"]]:   # still in its push phase
        lines.append(f"  {lv['id']} running: {PHASE_WORDS.get(lv['phase'], lv['phase'])} since {_age_text(lv['age_s'])}, "
                     f"{lv['rows']} change{'s' if lv['rows'] != 1 else ''}")
    for b in sm["last"]:
        what = OUTCOME_WORDS.get(b["outcome"], b["outcome"] or "?")
        if b.get("landing"):
            what = b["landing"]
        elif b["pushed_sha"]:
            what += f" {_short_sha(b['pushed_sha'])}" + (f" as {b['version']}" if b["version"] else "")
        checks = (f", checks {b['check_runs']} run{'s' if b['check_runs'] != 1 else ''}"
                  + (f" in {b['check_s']:.0f} s" if b["check_s"] is not None else "")) if b["check_runs"] is not None else ""
        deploy = AFTER_WORDS.get(b["after_push"], b["after_push"]) if b["after_push"] else (
            f"deploying since {_age_text(lv['age_s'])}" if lv and lv["id"] == b["id"] else "deploy pending")
        lines.append(f"  {b['id']} {_age_text(now - (b['ended'] or b['started']))} ago: {what}{checks}, {deploy}")
    return "\n".join(lines)
