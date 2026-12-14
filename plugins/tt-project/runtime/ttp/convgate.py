# SPDX-FileCopyrightText: © 2026 Tenstorrent USA, Inc.
# SPDX-License-Identifier: Apache-2.0
"""A ready urgent task never sleeps on a convenience gate.

An urgent task (urgent.is_urgent: priority 1 or better, or an `urgent: <why>` spec line) whose
dependencies are met starts now. Its start gate (a `start_after` delay, a `start_when` probe, a
`landed:#<id>` chain) stays only when the gate's `why` (or the probe itself) names a safety class
(CLASSES): the user's own word (a cited user message, project.USER_CITE, a cited message id or the
owner's order, agent or quiet window, _OWNER_CITE, or a `test -e <dir>/user-<x>` probe; a bare "until
the user's ok" cites none); a charter Restriction (a guard, Restriction or charter rule); a required
check or review before push (only as the token `safety: required check` or `safety: review before
push`); data loss; data that must accumulate (a data or measurement window that fills on its
own); a spend cap or provider window; a shared device or machine (a lock, hold or pause, a restart, upgrade,
reboot or power cycle; a lull, live traffic or a neighbour alone is a convenience);
another person's work; a real dependency on another task's new file or symbol, or on another task's or
project's result (RESULT, result_of: a why like `#12's report`, `another project's results` or `the
numbers from project <name>`, an `ack-wait probe` on a reply, or a `ttp detach --check` on a detached job). The user's word and a Restriction come first, so a gate citing either is filed
under it before any device word. A probe made only of `landed:#<id>` and `ttp landed --task <id>`
terms joined by && (`landed_only`) is a dependency on other tasks' landed work (LANDED), read from
the probe whatever its why says. Any other gate is a convenience and is dropped:

- task_add and task_update (coordinator._start_args callers, deferral_update) drop it at once, the
  task starts, and the reply note says so (`dropped_note`). A gate kept for a class records it in
  the `start_safety:<class>` label, so a later priority raise keeps it too.
- Daemon.release_urgent_gates (model-free, every tick, database only: no probe or subprocess)
  applies the same rule to stored queued tasks, so ones parked before an upgrade start on the
  first tick after it: one low observation per release, recorded handled (no coordinator wake).
- Daemon.check_slot_wait raises one event for an urgent task whose dependencies are met, held by
  a kept gate for coordinator.urgent_slot_wait_min while a worker slot is free, naming the gate.

The chain task_add adds for a file or symbol another open task adds (coordinator._overlap_chain) is
the last class by construction: task_add records it, and `tie_class` reads it from the task's overlap
label and its `landed:#<id>` wait, so a task parked before the label existed keeps it too.

A review chained behind its own suite gate (its only unmet dependencies are checks or suite tasks of
the change it reviews: work tasks with no branch, never a code, harness or review task, `suite_waits`) is a convenience too: Daemon.release_urgent_gates drops those
dependencies so the pair runs side by side, with one low observation (`review_suite_gate`), unless
the review's spec names that task's output (a result, log or report it reads).

Other dependencies (depends_on), waiting tasks' retry_when and every hold other than a start gate are
untouched. Accepted gap: the classes are read from words, so a `why` that names a class keeps its
gate whether or not it holds; the coordinator owns that word, and narrows an over-wide user-cited or
guard gate itself (a gate standing in for another task's output is a `landed:#<id>` dependency): the
daemon never narrows one."""
from __future__ import annotations

import json
import re
import shlex
from pathlib import Path

from . import urgent
from .project import USER_CITE
from .rulecite import PUSH_KINDS

LABEL = "start_safety"   # a kept gate's safety class (one of CLASSES' names); cleared with the deferral
DEPENDENCY = "a dependency on another task's new file or symbol"   # the class of task_add's overlap chain
PUSH_GATE = "a required check or review before push"   # the class of a `safety: required check` gate
LANDED = "a dependency on other tasks' landed work"   # the class of a probe made only of landed checks
RESULT = "a dependency on another task's or project's result"   # a reader that needs that output
_OUTPUT = r"\b(?:output|results?|logs?|reports?|numbers|measurements?|artifacts?|findings)\b"
# Another's result: `#12's report`, `another project's results`, `the reply from project beta`.
_PRODUCER = r"(?:#\d+|\b(?:an)?other (?:task|project)|\bproject [\w-]+)"
_GOT = rf"(?:{_OUTPUT}|\b(?:repl(?:y|ies)|answers?|responses?)\b)"   # an output, or a reply (a note's answer)
_RESULT = re.compile(rf"{_PRODUCER}['’]s\s+(?:[\w-]+\s+){{0,3}}?{_GOT}"
                     rf"|{_GOT}\s+(?:[\w-]+\s+){{0,2}}?(?:of|from|by)\s+(?:the\s+|task\s+)?{_PRODUCER}", re.I)
_LANDED_TERM = re.compile(r"landed:\s*#?\d+|ttp\s+landed\s+--task(?:=|\s+)#?\d+")

# The user's word beyond USER_CITE: a cited message id ('msg #N', '(#N)' next to user or owner) or the
# owner's order, agent, word or quiet window (an owner's order relayed by their agent is the user's word).
_OWNER_CITE = (r"\bmsgs?\s*#\d+|\b(?:user|owner)(?:'s)?\b[^\n.;()]{0,60}\(#\d+\)"
               r"|\bowner(?:'s)?\s+(?:own\s+)?(?:orders?|agent|words?|quiet\s+(?:window|order)|request|instructions?)\b")

# (class, words in the gate's why or the probe that name it)
CLASSES = (   # the user's word and a Restriction first: a gate citing either files under it
    # Only a cited user message or a user marker probe: a bare "until the user's ok" cites no word of
    # theirs, so it files under another class it names or drops (selfblock.py raises the same wording).
    ("the user's word", USER_CITE.pattern + r"|\btest -[ef] \S*/user-[\w.-]+|" + _OWNER_CITE),
    ("charter restriction", r"\brestrictions?\b|\bcharter\b|\bguard\w*"),
    # Only the structured token the coordinator prompt asks for: a bare "check" or "review" is a convenience.
    (PUSH_GATE, r"\bsafety\s*:\s*(?:" + PUSH_KINDS + r")\b"),
    ("data loss", r"\bdata[ -]?loss\b|\blos(?:e|es|ing|t) (?:data|work|state|results?)\b|\bcorrupt\w*|\bbackups?\b"),
    ("data that must accumulate", r"\bdata (?:that must|needs? to|has to|must) accumulate\b|\b(?:data|measurement) windows?\b"),
    ("spend cap or provider window", r"\bspend\w*|\bbudget\w*|\bcaps?\b|\bquotas?\b|\brate[ -]?limit\w*|\bcredits?\b"
                                     r"|\b(?:provider|usage|billing|token|rate|5[- ]?h(?:our)?) windows?\b"
                                     r"|\blimits? resets?\b|\bttp (?:budget|spend)\b"),
    ("shared device or machine", r"\bdevices?\b|\bmachines?\b|\bbox(?:es)?\b|\bnodes?\b|\bbrokers?\b|\blocks?\b"
                                 r"|\bholds?\b|\bpause[sd]?\b|\brestart\w*|\bupgrad\w*|\breboot\w*"
                                 r"|\bpower[ -]?cycl\w*|\breservations?\b|\ballocations?\b|\bmaintenance\b"
                                 r"|\bbroker-released\b|\bdevq\b"),
    ("another person's work", r"\b(?:another|other) (?:person|people|user|developer|engineer|team|contributor)s?\b"
                              r"|\bsomeone else\b|\bcolleagues?\b"),
    (DEPENDENCY,
     r"(?:#\d+|another task|its producer)\b.*\b(?:new |its )?(?:files?|symbols?|functions?|modules?|helpers?|api"
     r"|class(?:es)?|commands?|flags?|schema|columns?|tables?)\b"
     r"|\b(?:uses?|needs?|imports?|calls?|reuses?|builds? on) #\d+'?s?\b"),
)
_CLASSES = tuple((name, re.compile(rx, re.I | re.M)) for name, rx in CLASSES)


def safety_class(*texts: str | None) -> str | None:
    """The first safety class any of `texts` (a gate's why, its probe) names; None for a convenience."""
    for name, rx in _CLASSES:
        if any(t and rx.search(str(t)) for t in texts):
            return name
    return None


def user_word(*texts: str | None) -> bool:
    """Whether any of `texts` (a gate's why, its probe) cites the user's own word (CLASSES' first)."""
    return any(t and _CLASSES[0][1].search(str(t)) for t in texts)


def kept_class(labels: list) -> str | None:
    """The `start_safety:<class>` a task's labels recorded, else None."""
    for lb in labels if isinstance(labels, list) else []:
        if isinstance(lb, str) and lb.startswith(LABEL + ":") and lb[len(LABEL) + 1:].strip():
            return lb[len(LABEL) + 1:].strip()
    return None


def tie_class(labels: list, when: str | None) -> str | None:
    """DEPENDENCY when `when` waits on a task landing that the task's overlap label names (the chain
    task_add adds for a new file or symbol another task adds, coordinator._overlap_chain), else None."""
    if not when:
        return None
    from . import landed, overlap
    refs = {x for x in landed.task_refs(when) if str(x).isdigit()}
    named = {x for lb in labels if isinstance(lb, str) and lb.startswith(overlap.LABEL)
             for x in lb[len(overlap.LABEL):].partition(":")[0].split(",")}
    return DEPENDENCY if refs & named else None


def landed_only(when: str | None) -> bool:
    """Whether probe `when` is only `landed:#<id>` and `ttp landed --task <id>` terms joined by &&."""
    terms = str(when or "").split("&&")
    return bool(str(when or "").strip()) and all(_LANDED_TERM.fullmatch(t.strip()) for t in terms)


def detach_check(when: str | None) -> bool:
    """Whether probe `when` is one `ttp detach --check <rc...>` command (the ttp CLI by name or by a path
    to it, no shell operators): a wait on a detached job's result."""
    try:
        words = shlex.split(str(when or ""))
    except ValueError:
        return False
    return (len(words) > 3 and Path(words[0]).name == "ttp" and words[1:3] == ["detach", "--check"]
            and not any(set(w) & set(";&|<>$`\n") for w in words))


def result_of(why: str | None, when: str | None, where=None) -> bool:
    """Whether a gate waits on another task's or project's result: its why names one (_RESULT; a probe's
    paths and ids say nothing of whose output it reads), its probe waits on a detached job (detach_check),
    or is a reply wait (ackwait.is_probe; `where`, the project, lets its configured probe commands and
    its own ack_wait.py wrapper count)."""
    from . import ackwait
    if (why and _RESULT.search(str(why))) or detach_check(when):
        return True
    return ackwait.is_probe(when, where and where.config(), where and where.harness)


def gate_class(why: str | None, when: str | None, labels: list | None, where=None) -> str | None:
    """The safety class a start gate names: its why or probe, the class the check recorded, a chain
    on a task's new file, a probe that only waits for a landing, or a wait on another's result."""
    labels = labels or []
    return safety_class(why, when) or kept_class(labels) or tie_class(labels, when) \
        or (LANDED if landed_only(when) else None) or (RESULT if result_of(why, when, where) else None)


def judge(task: dict, after, when: str | None, why: str | None, labels: list | None = None, where=None
          ) -> tuple[bool, str | None]:
    """(drop, class) for gate (`after`, `when`, `why`) of `task` (its priority and spec as they will be):
    drop it when the task is urgent, has a gate and no safety class names it; `class` is the one
    found (also for a task that is not urgent, so a later raise keeps the gate)."""
    if not after and not when:
        return False, None
    cls = gate_class(why, when, labels, where)
    return (urgent.is_urgent(task) and cls is None), cls


def labels_for(cls: str | None, after, when) -> list[str]:
    """The label recording a kept gate's class."""
    return [f"{LABEL}:{cls}"] if cls and (after or when) else []


def gate_words(after, when: str | None, now: float | None = None) -> str:
    """'start_after <time>' and/or 'start_when <probe>', for notes."""
    parts = []
    if after:
        import time as _t
        mins = max(0.0, (float(after) - (_t.time() if now is None else now)) / 60)
        parts.append(f"start_after ({mins:.0f} min away)")
    if when:
        parts.append(f"start_when {str(when)[:160]!r}")
    return " and ".join(parts)


def why_words(why: str | None) -> str:
    """The gate's why as a note quotes it."""
    return f"why {str(why)[:200]!r}" if why else "no why"


def dropped_note(where: str, task: dict, after, when: str | None, why: str | None = None) -> str:
    """The reply note when an urgent task's convenience gate (its `why` quoted) was dropped."""
    return (f"{where}: dropped {gate_words(after, when)}: the task is urgent ({urgent.why(task) or 'priority 1'}) and "
            f"the gate's {why_words(why)} names no safety class (data loss, a spend cap or provider window, a shared device or "
            f"machine, a charter Restriction, a required check or review before push, another person's work, the user's word, a dependency on another "
            f"task's new file or symbol or another task's or project's result) and its probe is not only landed checks on other tasks, so it starts as soon as its dependencies are met; to keep a gate, give "
            f"`why` naming its class (another's result as `#12's report` or `the reply from project <name>`)")


def kept_note(where: str, task: dict, after, when: str | None, cls: str | None) -> str:
    """The reply note when an urgent task kept its gate for safety class `cls`; '' when not urgent or none."""
    if not cls or not (after or when) or not urgent.is_urgent(task):
        return ""
    how = ("its probe is only landed checks on other tasks" if cls == LANDED and landed_only(when)
           else "its why or probe names that class")
    return (f"{where}: kept {gate_words(after, when)} although the task is urgent: the gate is {cls} ({how})")


def stored(task: dict) -> tuple[list, dict]:
    """A task row's labels and deferral (db.deferral)."""
    from .db import deferral
    try:
        labels = json.loads(task.get("labels") or "[]")
    except (TypeError, ValueError):
        labels = []
    return (labels if isinstance(labels, list) else []), deferral(task)


def stored_class(task: dict) -> str | None:
    """The safety class a queued task's stored start gate names (its why, its probe, the class the
    check recorded, a chain on a task's new file), else None for a convenience."""
    labels, d = stored(task)
    return gate_class(d.get("why"), d.get("when"), labels)


# A checks or suite task: a work task with no branch (it changes nothing) whose title says so.
SUITE = re.compile(r"\b(?:checks?|suites?|tests?|pytest|ci)\b", re.I)


def needs_output(spec: str, tid: int) -> bool:
    """Whether a review's spec reads task `tid`'s output (`#<tid>` and an output word on one line)."""
    return any(re.search(rf"#{tid}\b", ln) and re.search(_OUTPUT, ln, re.I) for ln in (spec or "").splitlines())


def suite_waits(db, review: dict) -> list[int]:
    """A queued review's unmet dependencies when every one is a checks or suite task (a work task with no
    branch, SUITE in its title: a code, harness or review task changes the subject) of the change it reviews (it depends on that task, or names `#<id>` of it) and the
    review needs none's output; [] otherwise."""
    from .db import dependency_ids, review_subject
    if review.get("kind") != "review" or review.get("status") != "queued":
        return []
    subject = review_subject(review)
    unmet = db.unmet_dependencies([review]).get(review["id"]) or []
    if subject is None or not unmet or None in unmet or subject in unmet:
        return []
    for d in unmet:
        t = db.task(d)
        if not t or t["kind"] != "work" or t.get("branch") or not SUITE.search(t["title"] or "") or needs_output(review["spec"], d):
            return []
        if subject not in dependency_ids(t) and not re.search(rf"#{subject}\b", f"{t['title']}\n{t['spec']}"):
            return []
    return unmet
