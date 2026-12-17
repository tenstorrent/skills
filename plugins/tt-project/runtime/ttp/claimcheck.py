# SPDX-FileCopyrightText: © 2026 Tenstorrent USA, Inc.
# SPDX-License-Identifier: Apache-2.0
"""Status claims checked against live state before a message reaches the user. Model-free.

detect() finds the sentences that claim a live state: something is running, started, stopped, raised,
lowered, set, written, landed, deployed, pushed, restarted or rebooted. A plan or condition ('I'll start
X', 'once it is running', 'it will be deployed'), a negation before the verb and a question are not
claims; neither is text in backticks.

check() judges each claim sentence, first backing that applies:
- a `claims` entry of the message whose text matches the sentence: its `expect` probe's exit code when
  the daemon ran it before the batch (prerun: read-only, PROBE_TIMEOUT_S each, never inside a database
  transaction): 0 holds, 1 (or any other answer but 75, 255 or a timeout) does not; one with a future
  `due`, a `task` or an `action` is tracked by obligations.record_claims and sent as written;
- a config key it names (`budget.daily_usd`, or an ALIASES phrase such as 'daily cap') with 'to <value>':
  the live config must hold that value;
- the tasks (#id) and runs ('run 123') it names as a claim's subject, each by the claim of its own clause
  (_bound; an id after the verb, but a start verb's target, or after a hedge word is left out, a binding
  that is ambiguous is unverified, never false): a task running for 'running'/'restarted', started for
  'started', not running for 'stopped', done for the rest; a run running, any run for 'started', ended for
  the rest. A worker notify's own task and run (relayed after its run ended) count as running then.
A past-perfect ('had written') or past-progressive ('was running') claim about a done, cancelled or failed
task that has a run is history, not its state (_history): never judged false.
A sentence saying a machine cannot be reached ('unreachable', "can't reach", 'no route to' or 'from'; _reach, not
hedged before the phrase) is judged apart, by a matching `claims` probe that exited 0 or else by the
machines' reach record (reach.judge): false when a machine it names answered ssh within
ssh.reach_fresh_min, unverified when no probe of it is that fresh or the claim is seen from another
host ('From X, ...': the record holds this host's probes only). With a status verb too, any false wins.
Every message goes out as written: a claim that does not hold wakes the coordinator with a high
`claim_false` event, and a `claims` item that did not hold or could not be checked is counted in the
message's one footer line (footer, pushclaim.reply_footer). Callers: coordinator.apply (replies and notifies, turn and session mode) and
daemon.relay_worker_notifies (worker `ttp notify`, record and config checks only). handoff_mark() marks a
worker hand-off that claims a live state and cites no evidence (an artifact or a command-output path) in
the digest and its hand-off event. Any fault leaves the text as written: a message is never lost to this."""
from __future__ import annotations

import hashlib
import json
import os
import re
import subprocess
import time
import traceback

from . import jobstop, onhost

KIND = "claim_false"
UNVERIFIED = "(unverified)"
FALSE_MARK = "Not so when checked"
STATUS_TAIL = "\nStatus now: "   # "\n" + onhost.STATUS_HEAD: onhost.guard's appended status, never judged
PROBE_TIMEOUT_S = 10   # one claim probe before the batch is applied
PROBE_BUDGET_S = 30    # all of a batch's claim probes together
# Phrases that name a setting without its key.
ALIASES = {"daily cap": "budget.daily_usd", "daily budget": "budget.daily_usd", "daily spend cap": "budget.daily_usd"}

_RUN_V = r"running|restarted|rebooted"
_STOP_V = r"stopped|killed|disabled"
_VERB = re.compile(rf"(?i)\b(?P<v>{_RUN_V}|started|{_STOP_V}|raised|lowered|increased|written|landed|deployed|"
                   r"pushed|enabled|(?:(?<=\bis )|(?<=\bare )|(?<=\bwas )|(?<=\bwere )|(?<=\bnow )|(?<=\bbeen ))set|set(?= to\b))\b")
# Words before the verb (same clause) that make it a plan, condition or negation, not a claim.
_HEDGE = re.compile(r"(?i)(?:\b(?:will|shall|going to|plan(?:s|ned)? to|about to|want to|needs? to|to be|to get|"
                    r"not|never|no longer|once|until|when|after|if|before|unless|should|would|could|might|may|can|"
                    r"let me|i['’]ll|we['’]ll|it['’]ll|try(?:ing)? to|whether)\b|n['’]t\b)[^.!?;,\n]{0,60}$")
_CODE = re.compile(r"`[^`\n]*`")
_TASK = re.compile(r"(?i)(?<!msg )(?<!message )(?<!pr )(?<!issue )(?<!order )(?<!reply )(?<!messages )#(\d{1,9})\b")
_RUN = re.compile(r"(?i)\brun (\d{1,9})\b")
_KEY = re.compile(r"\b([a-z][a-z0-9_]*(?:\.[a-z][a-z0-9_]*)+)\b")
_VALUE = re.compile(r"(?i)\bto\s+\$?([\w.:-]+)")
# Verbs that only bind an id to an ended state ('#1 finished'); not claims on their own.
_ENDED = re.compile(r"(?i)\b(?:finished|completed|merged|ended|done|passed)\b")
_FILLER = {"task", "tasks", "run", "runs", "the", "both", "also", "too", "then", "and", "but"}
# Words that may stand between a verb and the id it is about ('started on #1').
_ATTACH = _FILLER | {"on", "in", "for", "at"}
_CLAUSE = re.compile(r"(?i)[,;]|\s(?:and|but)\s")
_SPLIT = re.compile(r"((?<=[.!?;])[ \t]+|\n)")
_WORD = re.compile(r"[a-z0-9]{3,}")
# What makes a claim verb a word in code, not a claim (claim_word): a dotted identifier, a path, a branch
# name or an option around it ('landed.check', 'ttp/t1-landed-x', '--landed'), a 'ttp' command before it, a
# shell prompt opening its line, or a determiner before it ('the landed module': an adjective).
_IN_TOKEN_BEFORE = re.compile(r"[./_@=:~-]$")
_IN_TOKEN_AFTER = re.compile(r"^(?:[/_(=@-]|[.:][\w/])")
_NO_CLAIM_BEFORE = re.compile(r"(?i)(?:^\s*\$\s.*|\bttp\s+|\b(?:the|a|an|its|our|their|whose|each|every)\s+)$")
_REACH = re.compile(r"(?i)\b(?:unreachable|not reachable|(?:can(?:no|['’])t|could(?: not|n['’]t)|unable to) (?:be )?reach(?:ed)?|"
                    r"no route (?:to|from))\b")


def _verb(sentence: str) -> str | None:
    """The claim verb of `sentence`, or None: a plan, condition, negation, question or no status verb."""
    s = _CODE.sub(" ", sentence)
    if not s.strip() or s.rstrip().endswith("?") or onhost.MARK in s or s.lstrip().startswith((FALSE_MARK, UNVERIFIED)):
        return None
    for m in _verbs(s):
        return m["v"].lower()
    from . import landed, pushclaim
    if landed._LITERAL_SHA.search(s) and pushclaim.said_live(s):
        return "live"   # a commit said to be live: _commit_claim judges it
    return None


# A reach phrase after these describes what happens during an outage, not the current state.
_REACH_COND = re.compile(r"(?i)\b(?:whenever|while|during|in case)\b[^.!?;,\n]{0,60}$")


def _reach(sentence: str) -> bool:
    """`sentence` says a machine cannot be reached, as a claim (not a question, plan or condition)."""
    s = _CODE.sub(" ", sentence)
    if not s.strip() or s.rstrip().endswith("?") or onhost.MARK in s or s.lstrip().startswith(FALSE_MARK):
        return False
    return any(not (_HEDGE.search(s[:m.start()]) or _REACH_COND.search(s[:m.start()])) for m in _REACH.finditer(s))


def _judge_reach(p, sentence: str, claims: list, now: float) -> tuple[str, str]:
    c = _entry(sentence, claims)
    if c and c.get("_rc") == 0:
        return "ok", "its check exited 0"
    from . import reach
    return reach.judge(p, sentence, now)


def claim_word(text: str, start: int, end: int) -> bool:
    """Whether the verb at text[start:end] is a word of prose a claim can rest on: not inside a backtick
    span or a command line, not part of an identifier, path or branch name, not an adjective after a
    determiner. False when unsure, so a claim check leaves the text as written."""
    line = text[text.rfind("\n", 0, start) + 1:start]
    return not (text.count("`", 0, start) % 2 or _IN_TOKEN_BEFORE.search(text[max(0, start - 1):start])
                or _IN_TOKEN_AFTER.search(text[end:end + 2]) or _NO_CLAIM_BEFORE.search(line))


def _verbs(s: str) -> list:
    """The unhedged claim verb matches of `s` (backticked code already blanked)."""
    return [m for m in _VERB.finditer(s) if not _HEDGE.search(s[:m.start()]) and claim_word(s, m.start(), m.end())]


_PAST_PERFECT = re.compile(r"(?i)\bhad\s+(?:\w+\s+){0,2}$")
_PAST_RUNNING = re.compile(r"(?i)\b(?:was|were)\s+$")


def _history(sentence: str) -> bool:
    """Every claim verb of `sentence` is past: 'had also written', 'was running' say what work did, not
    what its state is. One present claim beside them keeps the sentence a status claim."""
    s = _CODE.sub(" ", sentence)
    vs = _verbs(s)
    return bool(vs) and all(_PAST_PERFECT.search(s[:m.start()]) or _cls(m["v"].lower()) == "run"
                            and _PAST_RUNNING.search(s[:m.start()]) for m in vs) \
        and all(_PAST_PERFECT.search(s[:m.start()]) for m in _ENDED.finditer(s))


def _bound(sentence: str) -> list[tuple[str, int, str | None]]:
    """Each task ('task') and run ('run') id of `sentence` that a claim is about, with the class of the
    claim verb after it in its own clause (split on ',', ';', ' and ', ' but '), or of the first verb after
    it when its clause holds ids alone ('#1, #2 and #3 landed'), or of a start verb before it in a clause with
    no id before that verb when only small words stand between ('runs started on #1'); None where its own
    clause holds several classes. Any other id after a verb or a hedge word in its clause (the verb's
    object, 'after #1 landed'), or whose clause verb is hedged, is not claimed and left out. An id in
    parentheses is a citation and left out when its span has no claim verb but a verb is outside it."""
    s = _CODE.sub(" ", sentence)
    parens, stack = [], []
    for at, char in enumerate(s):
        if char == "(":
            stack.append(at)
        elif char == ")" and stack:
            parens.append((stack.pop(), at))
    verbs = [(m.start(), m.end(), _cls(m["v"].lower())) for m in _verbs(s)]
    verbs += [(m.start(), m.end(), "done") for m in _ENDED.finditer(s) if not _HEDGE.search(s[:m.start()])]
    verbs.sort()
    cuts = [0] + [m.end() for m in _CLAUSE.finditer(s)] + [len(s)]
    out = []
    for kind, rx in (("task", _TASK), ("run", _RUN)):
        for m in rx.finditer(s):
            lo = max(c for c in cuts if c <= m.start())
            hi = min(c for c in cuts if c > m.start())
            before, after = s[lo:m.start()], s[m.end():hi]
            if _HEDGE.search(before):
                continue   # 'after #1 landed', 'once #1 lands': a condition, not a claim about it
            if _VERB.search(before) or _ENDED.search(before):
                # Bound only as a start verb's subject-less target ('runs started on #1'); any other id
                # after a verb ('A review is running for #1') is its object: left out, never false.
                pre = [v for v in verbs if lo <= v[0] < m.start()]
                if not pre or pre[-1][2] != "start" or _TASK.search(s[lo:pre[-1][0]]) or _RUN.search(s[lo:pre[-1][0]]) \
                        or not set(re.findall(r"[a-z]+", s[pre[-1][1]:m.start()].lower())) <= _ATTACH:
                    continue
                out.append((kind, int(m.group(1)), pre[-1][2]))
                continue
            own = {c for at, _, c in verbs if m.end() <= at < hi}
            if not own and (_VERB.search(after) or _ENDED.search(after)):
                continue   # its clause's verb is a plan or a condition: no claim about it
            span = next(((a, b) for a, b in parens if a < m.start() and m.end() <= b), None)
            if not own and span and any(not span[0] < at < span[1] for at, _, _ in verbs) \
                    and not any(m.end() <= at < span[1] for at, _, _ in verbs):
                continue
            alone = set(re.findall(r"[a-z]+", _RUN.sub(" ", _TASK.sub(" ", s[lo:hi])).lower())) <= _FILLER
            nxt = [c for at, _, c in verbs if at > m.start()][:1] if alone else []
            cls = own or set(nxt)
            out.append((kind, int(m.group(1)), next(iter(cls)) if len(cls) == 1 else None))
    return out


def detect(text: str) -> list[str]:
    """The claim sentences of `text`."""
    return [s.strip() for s in _SPLIT.split(text or "")[::2] if _verb(s)]


def _cls(verb: str) -> str:
    return "run" if re.fullmatch(_RUN_V, verb) else "start" if verb == "started" else \
        "stop" if re.fullmatch(_STOP_V, verb) else "done"


def _entry(sentence: str, claims: list) -> dict | None:
    """The claim `sentence` states: half its text's words are in the sentence, or (a sentence of 4+ words that
    says it shorter or split over two) most of the sentence's words are in its text."""
    s = set(_WORD.findall(sentence.lower()))
    for c in claims or []:
        w = set(_WORD.findall(str((c or {}).get("text") or "").lower()))
        if w and (len(w & s) * 2 >= len(w) or len(s) >= 4 and len(w & s) * 3 >= len(s) * 2):
            return c
    return None


def _config_value(cfg: dict, key: str):
    cur = cfg
    for part in key.split("."):
        if not isinstance(cur, dict) or part not in cur:
            return KeyError
        cur = cur[part]
    return cur


def _same(live, said: str) -> bool:
    try:
        return float(live) == float(said.rstrip(".").replace(",", ""))
    except (TypeError, ValueError):
        return str(live).strip().lower() == said.rstrip(".").lower()


def _item(p, c: dict, now: float) -> tuple[str, str]:
    """A `claims` item's own verdict: ('ok' | 'false' | 'unverified', why)."""
    from . import obligations
    if obligations.memory_moot(p, c):
        return "ok", "its memory entry is retired or superseded"
    if c.get("task") not in (None, "") or c.get("action") not in (None, ""):
        return "ok", "tracked by its task"
    if c.get("due") not in (None, ""):
        from .obligations import _when
        if _when(c["due"], "claim due") > now:
            return "ok", "tracked until its due"
    if "_rc" not in c and str(c.get("expect") or "").strip() and not p.db.conn.in_transaction:
        c["_rc"] = _probe(p, str(c["expect"]))   # prerun did not run it (a replay, a worker notify): now
    rc = c.get("_rc")
    if rc == 0:
        return "ok", "its check exited 0"
    if rc not in (None, 75, 255, "timeout", "could not start"):
        return "false", f"its check `{str(c.get('expect'))[:120]}` exited {rc}"
    return "unverified", "its check could not run"


def claims_footer(p, claims: list | None, now: float | None = None) -> list[str]:
    """The footer items (pushclaim.reply_footer) counting `claims` entries that did not hold or could
    not be checked, e.g. '1 status claim not checked'; [] when all held. Any fault: []."""
    now = time.time() if now is None else now
    try:
        got = [_item(p, c, now)[0] for c in claims or [] if isinstance(c, dict)]
    except Exception:
        return []
    return [f"{n} status claim{'s' * (n != 1)} {what}"
            for n, what in ((got.count("false"), "did not hold"), (got.count("unverified"), "not checked")) if n]


def _commit_words(sentence: str, verb: str | None) -> bool | None:
    """None when `sentence` makes no landed or live claim _commit_claim judges by its commits; else
    whether it says live."""
    from . import pushclaim
    live = pushclaim.said_live(_CODE.sub(" ", sentence))
    return live if verb in ("landed", "deployed") or live else None


def _commit_claim(p, sentence: str, verb: str, fetches: dict) -> tuple[str, str] | None:
    """Judge a landed/live claim by the commits it names (pushclaim.commit_state, the reply footer's
    rule; `fetches`: the text's one push-branch fetch); None when it names none this repository
    holds, is neither claim, or no named commit can be judged here."""
    from . import identity, landed, pushclaim
    if (live := _commit_words(sentence, verb)) is None:
        return None
    running = (identity.running(p.state, os.getpid()) or {}) if live else None
    named = {}
    for sha in landed._LITERAL_SHA.findall(sentence):
        if (full := landed._commit(p.root, sha)) and full not in named:
            named[full] = sha

    got = pushclaim.claim_states(p, p.root, named, running, pushclaim.landed_live_claim(sentence), fetches)
    if not got:   # a live word is a claim only through its commits: none judged here, as the footer
        if named and verb != "live":
            return "unverified", "no commit to check here"
        return ("ok", "no commit to check here") if verb == "live" else None
    for want in ("false", "unverified"):
        if bad := [f"{sha} {words}" for sha, state, words in got if state == want]:
            return want, "; ".join(bad)
    return "ok", "commit ancestry"


def _judge(p, sentence: str, verb: str, claims: list, now: float, own: dict | None,
           fetches: dict) -> tuple[str, str]:
    """('ok' | 'false' | 'unverified', what is true or why)."""
    cls = _cls(verb)
    if (c := _entry(sentence, claims)) and (got := _item(p, c, now))[0] != "unverified":
        return got
    commit = _commit_claim(p, sentence, verb, fetches)
    low = sentence.lower()
    keys = [k for k in _KEY.findall(sentence)] + [v for a, v in ALIASES.items() if a in low]
    cfg = p.config()
    for key in keys:
        live = _config_value(cfg, key)
        if live is KeyError:
            continue
        if (m := _VALUE.search(sentence[sentence.find(key) if key in sentence else 0:])) and cls == "done":
            return ("ok", f"{key} is {live}") if _same(live, m.group(1)) else ("false", f"{key} is {live}")
    own = own or {}
    bad, good, open_ = [], 0, 0
    for kind, i, c in _bound(sentence):
        if commit and c == "done":
            continue   # the named commit judges this claim instead of the task's status
        if kind == "task":
            t = p.db.task(i)
            if not t:
                continue
            st = t["status"]
            if i == own.get("task"):   # the writer's own task, judged after its run ended: it ran when it wrote
                good, open_ = (good + 1, open_) if c in ("run", "start") else (good, open_ + 1)
                continue
            # A task handed off while its own detached jobs still run is at work on them (jobstop.task_job_count).
            jobs = st in onhost.OPEN_IDLE and c in ("run", "stop") and bool(jobstop.task_job_count(p, i))
            working = st == "running" or jobs
            ran = working or bool(p.db.one("SELECT id FROM runs WHERE task=? LIMIT 1", (i,)))
            if ran and st in ("done", "cancelled", "failed") and _history(sentence):
                good += 1   # an ended task that did work: 'had written' is history, not its state
                continue
            ok = {"run": working, "start": ran, "stop": not working, "done": st == "done"}.get(c)
            state = f"#{i} is {st}" + (", its detached jobs still running" if jobs else "")
        else:
            r = p.db.one("SELECT status FROM runs WHERE id=?", (i,))
            if not r:
                continue
            if i == own.get("run"):
                good, open_ = (good + 1, open_) if c in ("run", "start") else (good, open_ + 1)
                continue
            # A run that exists has started; 'running' and 'restarted' need it running, the rest ended.
            ok = {"run": r["status"] == "running", "start": True}.get(c, r["status"] != "running") if c else None
            state = f"run {i} is {r['status']}"
        if ok is None:
            open_ += 1   # which claim it is bound to is ambiguous: never judged false
        elif ok:
            good += 1
        else:
            bad.append(state)
    if bad:
        return "false", "; ".join(bad)
    if commit and commit[0] != "ok":
        return commit
    if good and not open_:
        return "ok", "task and run records"
    if commit:
        return commit
    return "unverified", "nothing could check it"


def _checked_sentences(text: str):
    """The sentences check judges: the text before onhost's honest status lines (the harness's own),
    split per segment."""
    for chunk, _block in onhost.segments((text or "").partition(STATUS_TAIL)[0]):
        yield from _SPLIT.split(chunk)[::2]


def _names_unfetched_commit(p, text: str) -> bool:
    """`text` makes a landed or live claim whose named commit and replacements are off the push branch."""
    from . import landed, pushclaim
    return any((v := _verb(s)) and _commit_words(s, v) is not None
               and any((full := landed._commit(p.root, sha))
                       and pushclaim.commit_state(p, p.root, full, None)[0] == "false"
                       for sha in landed._LITERAL_SHA.findall(s))
               for s in _checked_sentences(text))


def check(p, text: str, claims: list | None = None, now: float | None = None,
          own: dict | None = None, fetched: str | None = None) -> tuple[str, list[tuple[str, str]], int]:
    """(text, exactly as given, [(false sentence, what is true)], count nothing could check). `own`
    ({'task': id, 'run': id}): the writer's own task and run, whose state at the end of its run is not
    what its notify claimed. `fetched`: the push-branch tip prerun returned and the daemon passed
    directly to coordinator.apply; action keys never supply it."""
    now = time.time() if now is None else now
    from . import pushclaim
    try:
        false, unverified, fetches = [], 0, {
            pushclaim.PREFETCHED: fetched, pushclaim.Budget.KEY: pushclaim.Budget()}
        for s in _checked_sentences(text):
            verb, cut_off = _verb(s), _reach(s)
            if not verb and not cut_off:
                continue
            got = [_judge(p, s, verb, claims or [], now, own, fetches)] if verb else []
            got += [_judge_reach(p, s, claims or [], now)] if cut_off else []
            bad = [w for g, w in got if g == "false"]
            if bad:
                false.append((s.strip(), "; ".join(bad)))
            elif not all(g == "ok" for g, _ in got):
                unverified += 1
        return text, false, unverified
    except Exception:
        return text, [], 0


def raise_false(db, false: list, where: str, now: float | None = None) -> None:
    """Wake the coordinator with the claims of message `where` that did not hold (one high event)."""
    if not false:
        return
    lines = "; ".join(f"'{s[:200]}' ({why})" for s, why in false)
    fp = f"{KIND}:{where}:{hashlib.sha256(lines.encode()).hexdigest()[:12]}"
    if db.one("SELECT id FROM events WHERE fingerprint=?", (fp,)):
        return   # the same batch or run end applied again
    db.x("INSERT INTO events(ts,source,kind,fingerprint,severity,text,status) VALUES(?,?,?,?,?,?,?)",
         (time.time() if now is None else now, "daemon", KIND, fp, "high",
          f"{where} claimed what did not hold when checked before sending: {lines}. It was sent as written. "
          f"Tell that chat what is true now and fix or re-order the work; check live state before "
          f"you claim one"[:4000], "queued"))


def prerun(p, actions: list, env: dict | None = None) -> str | None:
    """Run the `expect` probes of the batch's reply and notify claims now, before the batch is applied, and
    keep each exit code as the claim's `_rc` (check reads it). Skipped inside a database transaction: a
    probe never holds the write lock. Bounded: PROBE_TIMEOUT_S each, PROBE_BUDGET_S in all. A batch whose
    reply or notify claims a commit landed or live that the local push-branch ref lacks gets that branch
    fetched once first, within a pushclaim.Budget, so check, inside the finish transaction, judges it by
    a fresh local ref (pushclaim.commit_state). Returns that fetch's tip for the daemon to pass
    directly to coordinator.apply; model action keys never carry this evidence."""
    if p.db.conn.in_transaction:
        return None
    from . import obligations, pushclaim
    fetched = None
    try:
        if any(isinstance(a, dict) and a.get("type") in ("reply", "notify")
               and _names_unfetched_commit(p, str(a.get("text") or ""))
               for a in actions or []) and (target := pushclaim._default(p, p.root)):
            fetched = pushclaim._fetch_cached(p.root, *target, {pushclaim.Budget.KEY: pushclaim.Budget()})
    except Exception:   # the scan is one input of the commit check: the probes below still run
        from .daemon import log   # daemon imports this module
        log(p, "claimcheck: commit scan failed, claim probes still run\n" + traceback.format_exc())
    end = time.monotonic() + PROBE_BUDGET_S
    for a in actions or []:
        if not isinstance(a, dict) or a.get("type") not in ("reply", "notify") or not isinstance(a.get("claims"), list):
            continue
        for c in a["claims"]:
            if not isinstance(c, dict) or not str(c.get("expect") or "").strip() or obligations.memory_moot(p, c):
                continue
            left = end - time.monotonic()
            if left <= 1:
                return fetched
            c["_rc"] = _probe(p, str(c["expect"]), env, min(PROBE_TIMEOUT_S, left))
    return fetched


def _probe(p, expect: str, env: dict | None = None, timeout: float = PROBE_TIMEOUT_S):
    """A claim probe's exit code ('timeout', 'could not start'), run as the daemon runs a start_when
    (landed.probe_command). When that rewrote it and the rewrite did not pass ('ttp landed' cannot tell of a
    commit in another repository), the probe as written runs too: a raw ancestor check that passes holds."""
    from .landed import probe_command
    from .probespawn import hidden
    end = time.monotonic() + timeout
    rc = None
    for cmd in dict.fromkeys((probe_command(expect, p), expect)):
        left = end - time.monotonic()
        if left <= 0.5:
            break
        try:
            run_cmd, run_env = hidden(cmd, env)
            got = subprocess.run(run_cmd, shell=True, cwd=str(p.root), env=run_env, stdout=subprocess.DEVNULL,
                                 stderr=subprocess.DEVNULL, timeout=left).returncode
        except subprocess.TimeoutExpired:
            got = "timeout"
        except OSError:
            got = "could not start"
        if got == 0 or rc is None:
            rc = got   # the raw probe only overrules the rewrite by passing
        if rc == 0:
            break
    return "timeout" if rc is None else rc


_EVIDENCE = re.compile(r"(?:^|[\s(\"'`])(?:/|~/|\./|\$\w+/)\S+|\b\S+\.(?:log|out|txt|json|jsonl|rc|csv)\b")


FALSE_KEY = "claims_false"   # result.json: the hand-off's claims its run's records disproved (Daemon._effect_claims)


def handoff_mark(result: dict, p=None) -> str:
    """' (false: ...)' for a hand-off whose 'no side effects' claim its run's records disproved; ' (not live:
    ...)' for one whose `needs_settings` the project `p` has not loaded (settingsreadback: a check that passed
    in a worktree is not live there); ' (unverified: ...)' for one whose summary claims a live state and cites no evidence."""
    try:
        res = result if isinstance(result, dict) else {}
        needs = res.get("needs_settings")
        if p is not None and isinstance(needs, list) and needs:
            from . import project, settingsreadback as sb
            bad = sb.unverified(sb.readback(project.settings_at(p.base), needs))
            if bad:
                return " (not live, not verified: " + "; ".join(
                    f"{r['key']} {r['state']}, loaded {json.dumps(r['loaded'])[:60]}" for r in bad)[:600] + ")"
        if res.get(FALSE_KEY):
            return f" (false, by the run's own records: {'; '.join(map(str, res[FALSE_KEY]))[:600]})"
        summary = str(res.get("summary") or "")
        if not detect(summary) or res.get("artifacts") or _EVIDENCE.search(summary):
            return ""
        return f" {UNVERIFIED[:-1]}: claims a live state, cites no command output)"
    except Exception:
        return ""
