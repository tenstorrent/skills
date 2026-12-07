# SPDX-FileCopyrightText: © 2026 Tenstorrent USA, Inc.
# SPDX-License-Identifier: Apache-2.0
"""Corrections: a user or chat message that points out something the project should have noticed or
done itself. The coordinator fixes that case and adds a `harness` task for the class of failure (the
detector, rule or default that would have caught it), so the next case is not left to the user.

Model-free, no model calls. At a coordinator turn's start the daemon flags each new inbound message
that is a likely correction (`flag`): one matching a small generic phrase list (PHRASES), one
repeating an earlier instruction (`repeats`: a sentence of REPEAT_WORDS+ words matching an inbound
sentence of the last REPEAT_S, exactly once normalized or nearly over the last REPEAT_NEAR; or an
instruction of any length sharing an anchor (`anchors`: a model name, an effort level, a config key,
a task id) and at least half its content words with one), or a message that answers or rejects
earlier output (`answers`: it quotes it or contradicts it; never a new instruction or a question)
while something says the project is stuck (`open_stall`: a stall event or a Course check line; a
correction still without a class fix is not one, or it would flag every later message, and neither is
Resource trouble, a machine fault rather than a miss). A relayer's own findings (kind 'finding') and a
relay re-send (`resends`: the same words delivered twice within RESEND_S, or relayed again with
context) are never flagged: neither is the user saying something again. A routine report (`report`:
a push acknowledgment or another status line naming a commit) asks for nothing and is never a repeat,
however alike two of them are. The digest tags the message
`[likely correction: <why>]`. After the turn (`settle`), each flagged message is recorded with its
class fix: a `harness` task (or one titled `upstream: ...`) the turn added, or the turn's `summary`
naming `correction #<id>` with its reason. A repeated request (`request`: 'I told you', 'N times',
'asked ... again', 'why was nothing done') is one the user says was already made and answered with no
change: its tag and Course check line ask for a queued task with a measurable change (any task kind
but a question or plan counts as its fix) or `correction #<id>: <why not>`; an explanation alone is no
fix. A second reason ('none') within REFUSE_S for the same class
(a repeat of the same first message, or a shared task id or config key: a model family or effort level
alone is too common to name one) is refused: it stays without a class fix. `correction #<id>: not a
correction` (a new instruction, say) is recorded as such and is never the prior 'none'.
One with neither, or refused, gets a Course check line in the next digest (a refused one until a
harness task comes, for up to a day; `digest_lines`). The daily review's efficiency audit lists each
correction of the last 24 h and the task that fixed its class, or none, and counts the repeated
instructions (`audit_line`).

A worker's result rows that name an LLM model (`llm_model`, or `model` when it names one) or an effort
(`metrics`, or a `tried`, `cells` or `results` row with its `run`) carry what that run used, read from its runs row (`check_claims`); a mismatch is
flagged in the result and the hand-off's digest notes."""
from __future__ import annotations

from collections import Counter
import json
import re
import time

from . import relaypin
from .db import DB

KEY = "corrections"   # kv: [{"msg", "ts", "why", "fix", "shown"}], newest last
KEEP_S = 7 * 86400
KEEP_N = 200
DAY = 86400
# Phrases of a message pointing out a miss. Generic and short: a false flag costs one tag and at most
# one Course check line; a missed one leaves the class gap open.
PHRASES = ("why didn't", "why did nobody", "why did no one", "why hasn't", "why haven't", "why wasn't",
           "keeps failing", "keep failing", "kept failing", "still failing", "stuck for", "you missed",
           "nobody noticed", "no one noticed", "didn't notice", "failed to notice", "failing to notice",
           "should have noticed", "should have caught", "lack of progress", "no progress",
           "i already asked", "i already told", "i told you", "as i said", "many times")
# A repeated request: the user says a request was already made and answered without a change.
_ASKED = r"(?:asked|asking|told|telling|said|saying|requested|mentioned|reminded)"
_REQUEST = re.compile(
    r"\bi(?: have| had|'ve)? (?:already )?(?:told|asked) you\b"
    rf"|\b{_ASKED}\b[^.?!\n]{{0,60}}\b(?:\d+|many|several|multiple|countless)\s+times\b"
    r"|\b(?:a (?:million|hundred|thousand|dozen)|so many|countless) times\b"
    r"|\bwhy (?:was|is|has|did) nothing\b|\bnothing (?:was|has been|got|is being) done\b"
    rf"|\b{_ASKED}\b[^.?!\n]{{0,40}}\bagain\b|\b(?:once|yet) again\b")
REQUEST = "repeated request"
NOT_FIX_KINDS = ("question", "plan")   # a repeated request's fix is a queued change, not more analysis
# Event kinds of a stall detector (no progress on a task or the project). Any such event not yet
# handled makes the next user message a likely correction.
STALL_KINDS = ("no_progress", "stall")
FIX_KINDS = ("harness",)
# A repeated instruction: a user round trip and a standing rule that did not reach the prompts. A
# sentence this short ('yes go ahead') repeats by nature; a near match is token-set Jaccard >= REPEAT_J
# (0.75: one word changed in 8 is 7/9), checked against only the newest REPEAT_NEAR sentences, and at
# most REPEAT_ROWS messages are read, so a flag costs the same however long the chat is.
REPEAT_WORDS = 5
REPEAT_S = 7 * 86400
REPEAT_J = 0.75
REPEAT_NEAR = 400
REPEAT_ROWS = 1000
RESEND_S = 60   # the same words again this soon are one message delivered twice, not a repeat
# Anchors: what makes a short instruction specific enough that its repeat is one ('yes go ahead' has
# none). An anchored instruction repeats an earlier one sharing an anchor and at least half its content
# words other than the anchors' own (ANCHOR_SHARE), and ANCHOR_MIN anchors or ANCHOR_MIN such words
# (a review of a task after its push shares only the anchor: a new instruction), checked against
# at most REPEAT_NEAR earlier clauses per anchor. A model or effort anchor alone names no class, so it
# needs one more shared word.
EFFORTS = ("minimal", "low", "medium", "high", "xhigh", "max")
_LEVEL = r"(minimal|low|medium|high|xhigh|max|extra[- ]high)"
_EFFORT = re.compile(rf"\b{_LEVEL}[- ]effort\b|\beffort\s*(?:[=:]|of|at|to|is)?\s*{_LEVEL}\b")
_MODEL = re.compile(r"\b(opus|sonnet|haiku|fable|codex|gemini|composer|gpt-?\d[\w.]*|o[134](?:-mini)?)\b")
_KEY = re.compile(r"\b[a-z][a-z0-9_]+(?:\.[a-z][a-z0-9_]+)+\b")   # checks.wrap_cmd; e.g. and i.e. are too short
NOT_KEYS = frozenset("py md json jsonl sh txt yaml yml toml js ts html css log cfg ini csv com org net io dev "
                     "ai".split())   # a file name or a domain, not a config key
_TASK = re.compile(r"(?:#|\btask\s*#|\btask\s+)(\d+)\b")
# A '#N' that names no task: a PR, issue, repo or message ref (a single reference or list, with
# up to two plain words between its kind and id, none relational or naming a task) and the
# rest of its list, or 'owner/repo#7'. A bare '#N' that is a message id of the same chat, either
# direction, is none either (_cited); 'task #N' always is one.
_NOT_TASK = re.compile(r"(?:\b(?:prs?|pulls?|pull\s+requests?|issues?|repos?|repositor(?:y|ies)|msgs?|messages?)"
                       r"(?:[:\s]*|[:\s]+(?:(?!(?:tasks?|reviews?|for|with|about|on|in|of|from|to|by|at|see|"
                       r"and|or|after|before)\b)[a-z]+[:\s]+){1,2}(?=#))"
                       r"|\b[\w.-]+/[\w.-]+\s*(?=#)|[\w.-](?<!\btask)(?=#))#?\d+\b"
                       r"(?:\s*(?:,\s*(?:and|or)\b|,|&|/|\band\b|\bor\b)\s*#\d+\b)*")
ANCHOR_SHARE = 0.5
ANCHOR_MIN = 2
MIN_ANCHOR_CLAUSE_WORDS = 2   # an anchored instruction needs a subject beyond its anchor
COMMON_DF = 10   # a word in this many earlier clauses is common talk, not what a clause is about
STOP = frozenset("a an the to of for on in at and or is are be it its this that these those with by from as "
                 "please pls now just again also do does you we i me my our your all any then than so but if "
                 "can could would should will it's that's".split())
_CLAUSE = re.compile(r"(?<=[?!;\n])|\.(?:\s+|$)")   # a dot inside a key or version does not end one
# A message that answers or rejects earlier output: it quotes it (a '>' line, or a quoted span of
# QUOTE_WORDS+ words an outbound message of the last REPEAT_S had) or contradicts it (REJECTS in a
# clause that is not a question, or a clause that is only 'no'). Only such a message counts as a
# correction by arriving during an open stall: a new instruction or a question there is not one.
SOFT_REJECTS = ("no, ", "nope", "actually,")   # 'no, stop that' may open an order
STRONG_REJECTS = ("that's wrong", "that is wrong", "is wrong", "was wrong", "not true", "not what i", "not right",
                  "incorrect", "that's not", "that is not", "you said", "you claimed", "you reported", "you wrote",
                  "but you")
REJECTS = STRONG_REJECTS + SOFT_REJECTS
QUOTE_WORDS = 3
# A routine report (`report`): every line only states what happened, machine-shaped, and names a commit:
# a push acknowledgment ('pushed <sha> to <branch> (fast-forward of <sha>; ...)', 'ttp push: not
# pushed ...') or another status line. Two of them share their shape, not a request, so neither is a
# repeat; a line asking or rejecting something ('please', '?', REJECTS) is no report.
_SHA = re.compile(r"\b(?=[0-9a-f]*[0-9])(?=[0-9a-f]*[a-f])[0-9a-f]{7,40}\b")
_STATUS = re.compile(r"^\W*(?:[\w.-]+(?:\s+[\w.-]+)?:\s*)?(?:not\s+)?(?:[a-z-]+ed|ok|done|up[- ]to[- ]date)\b")
_ASKS = re.compile(r"[?!]|\b(?:please|pls|must|should|need|needs|why|stop|don't|do not|never|always|make sure)\b")
_QUOTED = re.compile(r'"([^"\n]{8,300})"|“([^”\n]{8,300})”')
REFUSE_S = 7 * 86400   # a second 'none' for the same class this soon is refused
CLASS_ANCHORS = ("#", "key:", "msg#")   # the anchors specific enough to name a correction's class
_NOT = r"\s*:\s*not\s+a\s+correction\b"
# The open-ask overlap test (ask_words, answered_open_ask): words that name no ask's subject. Common
# words, the ask template's own (its recommendation, default and least-disruptive notes) and the words a
# rule is cited with. URLs are dropped first: a host or org name in a link is no subject either.
ASK_STOP = frozenset("""
    about above after again against also already another anything back because been before being below both
    could does doing done each either even every first from good have here into just keep keeps know last
    less like look looks made make many more most much must need needs never next only other over please
    really right same should since some still such sure than that their them then there these they thing
    things think this those through time today under until very want wants well were what when where which
    while will with within work works would your yours check checks checked run runs running ran
    ask asks asked question answer answers reply recommend recommends recommended recommendation default
    defaults decide decision approve option options blocking least disruptive considered reversible
    alternative task tasks user project restriction restrictions charter policy policies rule rules allowed
    forbids forbidden prohibits prohibited""".split())
ASK_WORDS = 3   # shared subject words that make a message touch an open ask
PLURAL_MIN_LEN = 4   # shorter words ending in s are not treated as plurals
# A correction's subject test (_correction_task_match) drops the project's common words first: the subject words of at
# least COMMON_SHARE of its last COMMON_TASKS task titles and specs, and of COMMON_MIN+ of them
# (the project's name, 'plugin', 'draft', 'device'). Sharing only those names no common subject.
COMMON_TASKS = 200
COMMON_SHARE = 0.1
COMMON_MIN = 5
_URL = re.compile(r"\b(?:https?://|www\.)\S+|\b[\w-]+(?:\.[\w-]+)+/\S*", re.I)
_ASK_CITE = re.compile(r"\bask\s*[#:]\s*(\d+)\b", re.I)   # a record naming the ask it answered
CLAIM_KEYS = ("tried", "cells", "results", "rows")   # hand-off fields whose dict rows may name a run
LLM_KEY = "llm_model"   # a row's LLM, always compared with its run's model; `model` only when it names an LLM
# Words of model ids that name no family (a version, size or mode): never what makes a value an LLM's.
_NOT_FAMILY = frozenset("latest preview auto default mini nano pro max ultra fast high low medium turbo thinking "
                        "reasoning chat instruct base large small lite flash".split())


def phrase(text: str) -> str:
    """The first PHRASES entry in `text`, or ''."""
    low = " ".join(str(text or "").lower().replace("’", "'").split())
    return next((x for x in PHRASES if x in low), "")


def request(text: str) -> str:
    """The words of `text` saying a request was already made and answered without a change, or ''."""
    low = " ".join(str(text or "").lower().replace("’", "'").split())
    m = _REQUEST.search(low)
    return m.group(0) if m else ""


def sentences(text: str) -> list[tuple[str, ...]]:
    """`text`'s sentences of REPEAT_WORDS+ words, each lowercased to its words only."""
    out = []
    for part in re.split(r"[!?;\n]+|\.(?:\s+|$)", str(text or "").lower().replace("’", "'")):
        words = tuple(re.findall(r"[a-z0-9]+(?:'[a-z]+)?", part))
        if len(words) >= REPEAT_WORDS:
            out.append(words)
    return out


SIGN_OFF_BODY = 4   # words a message says above its last line for that line to read as a sign-off
SIGN_OFF_TAIL = 2   # sentences at a message's end where standing boilerplate can sit


def _message_sign_off(text: str) -> tuple[str, ...] | None:
    """The sentence alone on the last line of a message that says something of its own above it (a sign-off),
    or None: under a bare opener ("Still wrong.") the last line is the message itself."""
    lines = [x for x in str(text or "").splitlines() if x.strip()]
    body = sum(len(x.split()) for x in lines[:-1])
    got = sentences(lines[-1]) if body >= SIGN_OFF_BODY else []
    return got[0] if len(got) == 1 else None


STANDING_ENDS = 3   # earlier messages that must end with a sentence for it to be standing boilerplate


def _message_sign_off_tail(text: str) -> frozenset:
    """The last two sentences of a message, never its first: where a sender's standing closing line sits, on its
    own line or after the body, with or without a short trailer under it."""
    got = sentences(text)
    return frozenset(got[max(1, len(got) - SIGN_OFF_TAIL):])


def _canonical_effort(level: str) -> str:
    return "xhigh" if level.startswith("extra") else level


def _anchored(text: str, msgs=()) -> tuple[frozenset, frozenset]:
    """(the anchors `text` names, the words those anchors are written with); a bare '#N' in `msgs` (the
    message ids of its chat) or in a PR, repo or message ref (_NOT_TASK) is no task anchor."""
    low = str(text or "").lower().replace("’", "'")
    refs = [m.span() for m in _NOT_TASK.finditer(low)]
    ms = [(f"effort:{_canonical_effort(next(g for g in m.groups() if g))}", m) for m in _EFFORT.finditer(low)]
    ms += [(f"model:{m.group(1)}", m) for m in _MODEL.finditer(low)]
    ms += [(f"key:{m.group(0)}", m) for m in _KEY.finditer(low) if m.group(0).rsplit(".", 1)[1] not in NOT_KEYS]
    ms += [(f"#{m.group(1)}", m) for m in _TASK.finditer(low)
           if not (m.group(0).startswith("#") and (int(m.group(1)) in msgs or any(a <= m.start() < b for a, b in refs)))]
    return (frozenset(a for a, _ in ms),
            frozenset(w for _, m in ms for w in re.findall(r"[a-z0-9]+", m.group(0))))


def anchors(text: str, msgs=()) -> frozenset:
    """The anchors `text` names: 'model:<family>', 'effort:<level>', 'key:<dotted.key>', '#<task id>'."""
    return _anchored(text, msgs)[0]


def _cited(db: DB, rows: list[dict]) -> dict:
    """{chat: the message ids of that chat, inbound or outbound (a reply cited back), a bare '#N' in `rows`
    (dicts with text and chat) names}."""
    want = sorted({int(m.group(1)) for r in rows for m in _TASK.finditer(str(r.get("text") or ""))
                   if m.group(0).startswith("#")})
    out: dict = {}
    for r in db.q("SELECT id, chat FROM messages WHERE id IN (SELECT value FROM json_each(?))",
                  (json.dumps(want),)) if want else ():
        out.setdefault(r["chat"], set()).add(int(r["id"]))
    return out


def clauses(text: str, msgs=()) -> list[tuple[tuple[str, ...], frozenset, bool, frozenset]]:
    """`text`'s clauses of any length: (its words, its anchors, whether it is a question, its content
    words other than the anchors' own, a plural 's' dropped)."""
    out = []
    for part in _CLAUSE.split(str(text or "").replace("’", "'")):
        words = tuple(re.findall(r"[a-z0-9]+(?:'[a-z]+)?", part.lower()))
        if words:
            anc, own = _anchored(part, msgs)
            rest = frozenset(w[:-1] if len(w) >= PLURAL_MIN_LEN and w.endswith("s") and not w.endswith("ss") else w
                             for w in _content_words(words) - own)
            out.append((words, anc, part.rstrip().endswith("?"), rest))
    return out


def _content_words(words: tuple) -> frozenset:
    return frozenset(w for w in words if w not in STOP)


def _near(a: frozenset, b: frozenset) -> bool:
    return len(a & b) >= REPEAT_J * len(a | b)


def _repeat_evidence(said: frozenset, prior: tuple, anc: frozenset, df: Counter) -> int:
    """How strongly a clause with words `said` and anchors `anc` repeats the earlier clause `prior` (by_anchor's
    row): a clause of only anchors counts the anchors it shares; else the words it shares that are not common
    talk (df) plus the task and key anchors it shares, less one when no such anchor is shared (a model or
    effort level alone names no subject)."""
    shared, specific = anc & prior[4], _specific(anc & prior[4])
    if not said:
        return len(shared)
    return len([w for w in said & prior[2] if df[w] < COMMON_DF]) + len(specific) - (not specific)


def repeats(db: DB, msgs: list[dict], now: float | None = None) -> dict[int, tuple[int, str]]:
    """{message id: (first id, sentence)} for the inbound messages in `msgs` with a sentence an earlier
    inbound message of the last REPEAT_S already had (or an anchored instruction of any length one
    already gave): the first message that said it, and the sentence as first said. A routine report
    (`report`: a push acknowledgment, a status line naming a commit) asks for nothing and never repeats, nor
    does a sign-off (`_message_sign_off`: the line a sender ends each message with, an earlier one ended with too, or
    `_message_sign_off_tail`: a closing sentence at least STANDING_ENDS earlier messages ended with)."""
    now = time.time() if now is None else now
    new = sorted((m for m in msgs if m.get("direction", "in") == "in" and m.get("kind", "user") != "finding"
                  and (m.get("text") or "").strip() and not report(m.get("text"))), key=lambda m: int(m["id"]))
    if not new:
        return {}
    rows = db.q("SELECT id, ts, text, chat FROM messages WHERE direction='in' AND kind!='finding' AND ts>=? AND id<? "
                "ORDER BY id DESC LIMIT ?", (now - REPEAT_S, int(new[-1]["id"]), REPEAT_ROWS))[::-1]
    cited = _cited(db, [*map(dict, rows), *new])
    first: dict[tuple, tuple[int, str]] = {}   # normalized sentence: (first id, its words)
    last: dict[tuple, float] = {}              # normalized sentence: when it was last said
    recent: list[tuple[frozenset, tuple]] = []
    closed: set[tuple] = set()               # sentences an earlier message ended with (`_message_sign_off`)
    ends: Counter = Counter()                # sentence: how many earlier messages ended with it (`_message_sign_off_tail`)
    by_anchor: dict[str, list[tuple]] = {}   # anchor: (id, ts, non-anchor content, clause, anchors)
    df: Counter = Counter()   # content word: how many earlier clauses had it
    out, i = {}, 0
    for m in new:
        mid = int(m["id"])
        while i < len(rows) and int(rows[i]["id"]) < mid:   # earlier messages only
            for s in sentences(rows[i]["text"]):
                if s not in first:
                    first[s] = (int(rows[i]["id"]), " ".join(s))
                    recent.append((frozenset(s), s))
                last[s] = float(rows[i]["ts"] or 0)
            closed.add(_message_sign_off(rows[i]["text"]))
            ends.update(_message_sign_off_tail(rows[i]["text"]))
            for words, anc, ask, rest in clauses(rows[i]["text"], cited.get(rows[i]["chat"], ())):
                df.update(rest)
                for a in anc if not ask else ():
                    got = by_anchor.setdefault(a, [])
                    got.append((int(rows[i]["id"]), float(rows[i]["ts"] or 0), rest, " ".join(words), anc))
                    del got[:-REPEAT_NEAR]
            i += 1
        recent = recent[-REPEAT_NEAR:]
        ts, end, tail = float(m.get("ts") or now), _message_sign_off(m.get("text")), _message_sign_off_tail(m.get("text"))
        for s in sentences(m.get("text") or ""):
            if s in tail and ends[s] >= STANDING_ENDS:   # a standing closing line many messages end with: no repeat
                continue
            hit = s if s in first else None
            if not hit:
                toks = frozenset(s)
                hit = next((o for t, o in recent if _near(toks, t)), None)   # oldest first
            # sooner: one message delivered twice (`resends`); a sign-off both end with: no repeat
            if hit and ts - last[hit] > RESEND_S and not (s == end and hit in closed):
                out[mid] = first[hit]
                break
        if mid in out:
            continue
        for words, anc, ask, said in clauses(m.get("text") or "", cited.get(m.get("chat"), ())):
            if ask or not anc or len(_content_words(words)) < MIN_ANCHOR_CLAUSE_WORDS:
                continue
            cands = sorted({c for a in anc for c in by_anchor.get(a, ())},
                           key=lambda c: (c[0], c[3]))   # oldest first
            hit = next((c for c in cands if len(said & c[2]) >= ANCHOR_SHARE * len(said) and ts - c[1] > RESEND_S
                        and _repeat_evidence(said, c, anc, df) >= ANCHOR_MIN), None)
            if hit:
                out[mid] = (hit[0], hit[3])
                break
    return out


def report(text: str) -> bool:
    """Whether `text` is only a routine report (_STATUS lines naming a commit), never a request."""
    lines = [x for x in str(text or "").lower().replace("’", "'").splitlines() if x.strip()]
    return bool(lines) and all(_SHA.search(x) and _STATUS.match(x) and not _ASKS.search(x)
                               and not any(r in x for r in REJECTS) for x in lines)


def _normalized_text(text: str) -> str:
    return " ".join(str(text or "").lower().split())


def resends(db: DB, msgs: list[dict], now: float | None = None) -> set[int]:
    """The ids of the messages in `msgs` that a relay sent again, not the user repeating them: words
    (case and whitespace aside) an earlier inbound message already had within RESEND_S (one message
    delivered twice), or, for a relayed message (with a relayer's context), one of the last REPEAT_S
    from the same chat (the same words passed on again to carry new context)."""
    now = time.time() if now is None else now
    out = set()
    for m in msgs:
        said = _normalized_text(m.get("text") or "")
        if m.get("direction", "in") != "in" or m.get("kind", "user") != "user" or not said:
            continue
        ts, relayed = float(m.get("ts") or now), bool((m.get("context") or "").strip())
        rows = db.q("SELECT ts, chat, text FROM messages WHERE direction='in' AND kind='user' AND ts>=? AND id<? "
                    "ORDER BY id DESC LIMIT ?", (min(now, ts) - (REPEAT_S if relayed else RESEND_S), int(m["id"]),
                                                 REPEAT_ROWS))
        if any(_normalized_text(r["text"]) == said and (float(r["ts"]) >= ts - RESEND_S or relayed and r["chat"] == m.get("chat"))
               for r in rows):
            out.add(int(m["id"]))
    return out


def _records(db: DB) -> list[dict]:
    got = db.kv(KEY, []) or []
    return [r for r in got if isinstance(r, dict) and str(r.get("msg", "")).isdigit()]


def _pending(db: DB, now: float) -> list[dict]:
    """Recorded corrections with no class fix, not shown yet (or refused a second 'none'), younger than a
    day, with no harness task added since they arrived."""
    out = []
    for r in _records(db):
        if r.get("fix") or r.get("shown") and not r.get("refused") or now - float(r.get("ts") or 0) > DAY:
            continue
        if _later_fix(db, r):
            continue
        out.append(r)
    return out


def _correction_task_match(db: DB, mid: int, cls):
    """Whether a task's title and spec (one string) are about correction message `mid` of class `cls`:
    it cites the message ('correction #<id>', 'msg #<id>', 'message #<id>'), names a class anchor, or
    shares ASK_WORDS+ subject words with the message. A class of number anchors only ('#<n>', 'msg#<n>')
    names no anchor a task can match: a task cites task and PR numbers for other reasons too. The
    project's common words (_common) are no subject words."""
    said = db.one("SELECT text FROM messages WHERE id=?", (int(mid),))
    words = ask_words(said["text"]) - _common(db) if said else set()
    cite = re.compile(rf"\b(?:correction|msg|message)\s*#?{int(mid)}\b", re.I)
    cls = _specific(cls)
    terms = [a.removeprefix("key:") for a in cls if not a.startswith("msg#")] \
        if any(a.startswith("key:") for a in cls) else []
    return lambda text: bool(
        cite.search(text) or any(re.search(rf"(?<![\w.]){re.escape(t)}(?![\w.]*\w)", text.lower()) for t in terms)
        or len(words & ask_words(text)) >= ASK_WORDS)


def _common(db: DB) -> set[str]:
    """The subject words (ask_words) common across the project's recent tasks: in COMMON_MIN+ and at least
    COMMON_SHARE of its last COMMON_TASKS titles and specs."""
    rows = db.q("SELECT title, spec FROM tasks ORDER BY id DESC LIMIT ?", (COMMON_TASKS,))
    seen: dict[str, int] = {}
    for r in rows:
        for w in ask_words(f"{r['title'] or ''}\n{r['spec'] or ''}"):
            seen[w] = seen.get(w, 0) + 1
    bar = max(COMMON_MIN, COMMON_SHARE * len(rows))
    return {w for w, n in seen.items() if n >= bar}


def _later_fix(db: DB, rec: dict) -> str:
    """The first harness (or upstream:) task added since correction `rec` arrived that is about it
    (_correction_task_match). Any other harness task is no fix of it."""
    rows = db.q(f"SELECT id, title, spec FROM tasks WHERE created>=? AND (kind IN ({','.join('?' * len(FIX_KINDS))}) "
                "OR lower(title) LIKE 'upstream:%') ORDER BY id", (float(rec.get("ts") or 0), *FIX_KINDS))
    if not rows:
        return ""
    about = _correction_task_match(db, int(rec["msg"]), rec.get("class"))
    return next((f"#{r['id']}" for r in rows if about(f"{r['title'] or ''}\n{r['spec'] or ''}")), "")


def ask_words(text: str) -> set[str]:
    """The subject words of `text` an open ask can share: 4+ letters, outside URLs, not in ASK_STOP."""
    return {w for w in re.findall(r"[a-z][a-z0-9_]{3,}", _URL.sub(" ", str(text or "").lower())) if w not in ASK_STOP}


def answered_open_ask(text: str, ask_text: str) -> bool:
    """Whether message `text` can answer the open ask `ask_text`: a short yes/no or hand-back to its
    recommendation, or ASK_WORDS+ subject words shared with it (ask_words)."""
    from . import unblock
    t = str(text or "").strip()
    if t and len(t.split()) <= unblock.BARE_MAX_WORDS and (unblock._BARE.search(t) or unblock.handback(t)):
        return True
    return len(ask_words(t) & ask_words(ask_text)) >= ASK_WORDS


def false_ask_answer(db: DB, rec: dict) -> bool:
    """Whether stored correction `rec` was recorded as answering an open ask (its why or class names
    'ask #<id>' or 'ask:<id>') that its message does not answer (answered_open_ask). Unknown rows: False."""
    m = next((x for x in map(_ASK_CITE.search, [str(rec.get("why") or ""), *map(str, rec.get("class") or ())]) if x),
             None)
    if not m:
        return False
    ask = db.one("SELECT text FROM messages WHERE id=? AND kind='ask' AND direction='out'", (int(m.group(1)),))
    said = db.one("SELECT text FROM messages WHERE id=?", (int(rec["msg"]),))
    return bool(ask and said) and not answered_open_ask(said["text"], ask["text"])


BARE_TASK_ID_MAX = 6   # digits of a bare task id; longer digit strings are considered as commit ids
TASK_ID_GROUP = 2   # the id capture in the task-reference pattern shared by link_fix and relink


def link_fix(p, tid: int, target: str, repo: str | None = None) -> str:
    """Record the later fix of the correction class whose fix task `tid` was cancelled: `target` is a
    done task of this project ('#<id>', '<id>' or '<project>#<id>') or a commit in `repo`, the harness or
    the project root. `recurring` then treats the class as fixed while that task stays done. ValueError
    for a task that is not cancelled, an unknown, open, failed or cancelled fix task, one of another
    project, or a commit found nowhere."""
    from pathlib import Path
    from .landed import _commit
    task = p.db.task(tid)
    if not task:
        raise ValueError(f"no task #{tid}")
    if task.get("status") != "cancelled":
        raise ValueError(f"not recorded: task #{tid} is {task.get('status')}, not cancelled (re-point a "
                         f"correction's fix with `ttp task <project> relink-fix <correction> <task> --why ...`)")
    t = target.strip()
    m = re.fullmatch(r"(?:([\w.-]+)?#|task:)?(\d{1,6})", t)
    if m and (t[0] == "#" or "#" in t or t.startswith("task:") or len(t) <= BARE_TASK_ID_MAX):
        if m.group(1) and m.group(1) != p.name:
            raise ValueError(f"not recorded: {t} is a task of project {m.group(1)}, not {p.name}")
        fid = int(m.group(TASK_ID_GROUP))
        fix = p.db.task(fid)
        if not fix or fid == tid:
            raise ValueError(f"not recorded: no task #{fid} in project {p.name}" if not fix
                             else "not recorded: a task cannot be its own fix")
        if fix.get("status") != "done":
            raise ValueError(f"not recorded: fix task #{fid} is {fix.get('status')}, not done")
        p.db.x("INSERT OR REPLACE INTO task_class_fix(task, fix_task, sha, repo, ts) VALUES(?,?,?,?,?)",
               (tid, fid, "", "", time.time()))
        return f"task #{tid}: its correction class is recorded as fixed by task #{fid}"
    if not re.fullmatch(r"[0-9a-fA-F]{7,64}", t):
        raise ValueError(f"not recorded: {t!r} is neither a task id ('#<id>') nor a commit sha")
    roots = [Path(repo).expanduser()] if repo else []
    roots += [p.harness, p.root]
    for r in roots:
        full = _commit(r, t) if r.exists() else ""
        if full:
            p.db.x("INSERT OR REPLACE INTO task_class_fix(task, fix_task, sha, repo, ts) VALUES(?,?,?,?,?)",
                   (tid, None, full, str(r), time.time()))
            return f"task #{tid}: its correction class is recorded as fixed by {full[:10]} in {r}"
    raise ValueError(f"not recorded: no commit {t} in {', '.join(str(r) for r in roots)}")


def own_fix(db: DB, rec: dict) -> str:
    """Correction `rec`'s own recorded answer (its `fix`, set by settle or relink): 'not' (not a correction),
    or its fix task '#<id>' once done (a cancelled one: the later fix it was relinked to); else ''. A reason
    ('none') or a fix still open is no fix yet."""
    fix = str(rec.get("fix") or "")
    if fix == "not":
        return fix
    task = db.task(int(fix[1:])) if fix[:1] == "#" and fix[1:].isdigit() else None
    if not task:
        return ""
    if task.get("status") == "done":
        return fix
    return fixed_by(db, int(fix[1:])) if task.get("status") == "cancelled" else ""


def fixed_by(db: DB, tid: int) -> str:
    """The recorded later fix of cancelled fix task `tid` while it holds ('#<id>' of a task still done,
    or a commit sha), else ''."""
    try:
        r = db.one("SELECT fix_task, sha FROM task_class_fix WHERE task=?", (int(tid),))
    except Exception:   # an older database without the table
        return ""
    if not r:
        return ""
    if r["sha"]:
        return r["sha"]
    fix = db.task(int(r["fix_task"])) if r["fix_task"] is not None else None
    return f"#{r['fix_task']}" if fix and fix.get("status") == "done" else ""


def relink(p, mid: int, target: str, why: str, now: float | None = None) -> str:
    """Re-point correction `mid`'s fix to task `target` ('#<id>', '<id>' or '<project>#<id>' of this
    project), whatever the status of the old or new fix task: a fix linked by mistake, or one a later
    task replaced. The change and its reason are kept on the record (`relinked`). ValueError for an
    unknown correction or task, another project's task, the same fix, or no reason."""
    why = " ".join(str(why or "").split())
    if not why:
        raise ValueError("not recorded: say why the fix changes (--why)")
    t = str(target or "").strip()
    m = re.fullmatch(r"(?:([\w.-]+)?#|task:)?(\d{1,6})", t)
    if not m:
        raise ValueError(f"not recorded: {t!r} is not a task id ('#<id>')")
    if m.group(1) and m.group(1) != p.name:
        raise ValueError(f"not recorded: {t} is a task of project {m.group(1)}, not {p.name}")
    fid = int(m.group(TASK_ID_GROUP))
    if not p.db.task(fid):
        raise ValueError(f"not recorded: no task #{fid} in project {p.name}")
    recs = _records(p.db)
    rec = next((r for r in recs if str(r.get("msg")) == str(int(mid))), None)
    if rec is None:
        raise ValueError(f"not recorded: no correction #{int(mid)}")
    old = str(rec.get("fix") or "")
    if old == f"#{fid}":
        raise ValueError(f"not recorded: correction #{int(mid)}'s fix is already #{fid}")
    rec["fix"] = f"#{fid}"
    rec.setdefault("relinked", []).append({"from": old, "to": f"#{fid}", "why": why[:300],
                                           "ts": time.time() if now is None else float(now)})
    p.db.set_kv(KEY, recs)
    return f"correction #{int(mid)}: fix {old or '(none)'} -> #{fid} ({why[:300]})"


def open_stall(db: DB, cfg: dict | None, now: float | None = None) -> str:
    """What says the project is stuck right now, or ''. Cheapest first."""
    now = time.time() if now is None else now
    if db.one(f"SELECT 1 FROM events WHERE status!='handled' AND kind IN ({','.join('?' * len(STALL_KINDS))})",
              STALL_KINDS):
        return "open stall"
    from . import course
    if course.digest_lines(db, cfg, now)[0]:
        return "open Course check"
    return ""


def _rejects(low: str, phrases) -> bool:
    """A clause that is only 'no', or holds one of `phrases`."""
    return bool(re.fullmatch(r"(no|nope|wrong)\W*", low) or any(x in low + " " for x in phrases))


def answers(db: DB, m: dict, now: float | None = None) -> str:
    """How message `m` answers or rejects earlier output ('quotes earlier output', 'contradicts it'),
    or '' for a new instruction, a question or anything else."""
    now = time.time() if now is None else now
    text = str(m.get("text") or "").replace("’", "'")
    clauses = [low for part in _CLAUSE.split(text) if (low := " ".join(part.lower().split())) and not low.endswith("?")]
    if any(relaypin.opens_order(x) for x in clauses) and not any(
            _rejects(x, STRONG_REJECTS if relaypin.opens_order(x) else REJECTS) for x in clauses):
        return ""   # a stop order or added scope, contradicting nothing stated: an order, not a correction
    if any(line.lstrip().startswith(">") for line in text.splitlines()):
        return "quotes earlier output"
    spans = [_normalized_text(a or b) for a, b in _QUOTED.findall(text)]
    spans = [x for x in spans if len(x.split()) >= QUOTE_WORDS]
    if spans:
        outs = db.q("SELECT text FROM messages WHERE direction='out' AND ts>=? AND id<? ORDER BY id DESC LIMIT ?",
                    (now - REPEAT_S, int(m["id"]), REPEAT_NEAR))
        said = [_normalized_text(r["text"]) for r in outs]
        if any(x in o for x in spans for o in said):
            return "quotes earlier output"
    return "contradicts it" if any(_rejects(low, REJECTS) for low in clauses) else ""


def flag(db: DB, cfg: dict | None, msgs: list[dict], now: float | None = None) -> dict[int, str]:
    """{message id: why} for the inbound messages in `msgs` that are likely corrections. Rows without
    a `text` column (the daemon's turn-sizing query) get theirs read here."""
    out, stall, rep = {}, None, None
    bare = [int(m["id"]) for m in msgs if "text" not in m]
    if bare:
        full = {r["id"]: r for r in db.q(f"SELECT id, ts, direction, kind, chat, text, context FROM messages WHERE id IN "
                                         f"({','.join('?' * len(bare))})", bare)}
        msgs = [full.get(int(m["id"]), m) if "text" not in m else m for m in msgs]
    msgs = [dict(m) for m in msgs if m.get("kind", "user") != "finding"]
    again = resends(db, msgs, now)
    msgs = [m for m in msgs if int(m["id"]) not in again]
    from . import rulematch
    for m in msgs:
        if m.get("direction", "in") != "in":
            continue
        rulematch.note(db, m)   # the older rules this message overrides, for the digest
        if hit := request(m.get("text") or ""):
            out[int(m["id"])] = f"{REQUEST} '{hit[:40]}'"
            continue
        hit = phrase(m.get("text") or "")
        if hit:
            out[int(m["id"])] = f"phrase '{hit}'"
            continue
        if rep is None:
            rep = repeats(db, msgs, now)
        if int(m["id"]) in rep:
            out[int(m["id"])] = f"repeats #{rep[int(m['id'])][0]}"
            continue
        if stall is None:
            stall = open_stall(db, cfg, now)
        if stall and (how := answers(db, m, now)):
            out[int(m["id"])] = f"{stall}: {how}"
    return out


def tag(why: str, mid: int | None = None) -> str:
    if str(why).startswith(REQUEST):   # answered before with no change: this turn queues one or says why not
        return (f" [likely correction: {why}: queue a task with a measurable change or say "
                f"`correction #{mid if mid is not None else '<id>'}: <why not>` in summary; an explanation alone "
                "is no answer]")
    return f" [likely correction: {why}]"


def class_fix(db: DB, actions: list, summary: str, mid: int, since: float, why: str = "", cls=()) -> str:
    """The turn's class fix for message `mid` of class `cls`: '#<task>' it added that is about it (_correction_task_match),
    'reason' its summary gave, or ''. For a repeated request (`why`) any queued change about it counts: a
    task of a kind not in NOT_FIX_KINDS. A task about another correction of the turn is no fix of this one."""
    req = str(why or "").startswith(REQUEST)
    titles = [str(a.get("title") or "") for a in actions if isinstance(a, dict) and a.get("type") == "task_add"
              and (a.get("kind") in FIX_KINDS or str(a.get("title") or "").strip().lower().startswith("upstream:")
                   or (req and str(a.get("kind") or "work") not in NOT_FIX_KINDS))]
    if titles:
        about = _correction_task_match(db, mid, cls)
        for row in db.q(f"SELECT id, title, spec FROM tasks WHERE created>=? AND title IN "
                        f"({','.join('?' * len(titles))}) ORDER BY id", (since, *titles)):
            if about(f"{row['title'] or ''}\n{row['spec'] or ''}"):
                return f"#{row['id']}"
    if re.search(rf"\bcorrection\s*#?{int(mid)}{_NOT}", summary or "", re.I):
        return "not"
    if re.search(rf"\bcorrection\s*#?{int(mid)}\b", summary or "", re.I):
        return "reason"
    return ""


def _specific(cls) -> set:
    return {a for a in cls or () if a.startswith(CLASS_ANCHORS)}


def _class(why: str, text: str, msgs=()) -> list[str]:
    """A correction's class: its message's task ids and config keys, and for a repeat the message it
    repeats (CLASS_ANCHORS); a model family or effort level alone names no class."""
    out = _specific(anchors(text, msgs))
    if m := re.fullmatch(r"repeats #(\d+)", str(why or "")):
        out.add(f"msg#{m.group(1)}")
    return sorted(out)


def _refuse_repeated_reason(recs: list[dict], rec: dict, fix: str, now: float) -> str:
    """`fix` for `rec`, or '' when it is a reason ('none') and another correction of the same class
    already got one within REFUSE_S: then `rec` is marked refused with that one's id. A refused one
    stays refused on 'not a correction'; a class fix clears it."""
    if fix == "not" and rec.get("refused"):
        return ""
    if fix != "reason":
        if fix:
            rec.pop("refused", None)
        return fix
    cls = _specific(rec.get("class"))   # records from before CLASS_ANCHORS may hold generic anchors
    prior = next((r for r in recs if r is not rec and r.get("fix") == "reason" and cls & _specific(r.get("class"))
                  and now - float(r.get("ts") or 0) <= REFUSE_S), None) if cls else None
    if not prior:
        return fix
    rec["refused"] = f"#{prior['msg']}"
    return ""


def settle(db: DB, note: dict, actions: list, summary: str, started: float, now: float | None = None) -> None:
    """After a coordinator turn: record its flagged messages with their class fix, and mark the
    correction lines its digest showed (those recorded before it started) as shown, with this turn's
    class fix if it made one. A second 'none' for one class within REFUSE_S is refused (_refuse_repeated_reason)."""
    now = time.time() if now is None else now
    recs = _records(db)
    by_msg = {int(r["msg"]): r for r in recs}
    for r in recs:
        if not r.get("fix") and (not r.get("shown") or r.get("refused")) and float(r.get("ts") or 0) < started:
            r["shown"] = True
            r["fix"] = _refuse_repeated_reason(recs, r, class_fix(db, actions, summary, int(r["msg"]), started, r.get("why") or "",
                                                 r.get("class")) or _later_fix(db, r), now)
    got = {int(k): v for k, v in (note.get("corrections") or {}).items()}
    rows = [dict(r) for r in db.q(f"SELECT id, text, chat FROM messages WHERE id IN ({','.join('?' * len(got))})",
                                  list(got))] if got else []
    texts, chats, cited = {r["id"]: r["text"] or "" for r in rows}, {r["id"]: r["chat"] for r in rows}, _cited(db, rows)
    for mid, why in got.items():
        cls = (by_msg[mid].get("class") if mid in by_msg
               else _class(str(why), texts.get(mid, ""), cited.get(chats.get(mid), ())))
        fix = class_fix(db, actions, summary, mid, started, str(why), cls)
        if mid in by_msg:
            by_msg[mid]["fix"] = by_msg[mid].get("fix") or _refuse_repeated_reason(recs, by_msg[mid], fix, now)
            continue
        rec = {"msg": mid, "ts": now, "why": str(why)[:80], "class": cls, "shown": False}
        rec["fix"] = _refuse_repeated_reason(recs, rec, fix, now)
        recs.append(rec)
        by_msg[mid] = rec
    recs = [r for r in recs if now - float(r.get("ts") or 0) <= KEEP_S][-KEEP_N:]
    db.set_kv(KEY, recs)


def digest_lines(db: DB, now: float | None = None) -> list[str]:
    """One Course check line for the corrections the turn that handled them gave no class fix, and one
    for those whose 'none' was refused; [] when there are none."""
    now = time.time() if now is None else now
    got = _pending(db, now)
    out = []
    asks = [r for r in got if not r.get("refused") and str(r.get("why") or "").startswith(REQUEST)]
    for r in asks:
        out.append(f"- repeated request without a change: user message #{r['msg']} repeats a request already "
                   "answered and got no queued task | queue a task with a measurable change, or say "
                   f"`correction #{r['msg']}: <why not>` in summary; an explanation alone is no answer")
    plain = [r for r in got if not r.get("refused") and r not in asks]
    if plain:
        ids = ", ".join(f"#{r['msg']}" for r in plain)
        one = plain[0]["msg"] if len(plain) == 1 else "<id>"
        out.append(f"- correction without a class fix: user message{'s' if len(plain) > 1 else ''} {ids} pointed "
                   "out a miss and got no `harness` task or `upstream:` note | add a `harness` task for the detector, "
                   f"rule or default that would have caught it, or say `correction #{one}: <why not>` in summary "
                   f"(`correction #{one}: not a correction` for a new instruction)")
    refused = [r for r in got if r.get("refused")]
    if refused:
        out.append("- correction 'none' refused: " + ", ".join(f"#{r['msg']} (same class as {r['refused']})"
                                                              for r in refused)
                   + " got a reason instead of a class fix twice within 7 days | record the class fix or add a "
                   "`harness` task for it; another reason is not accepted")
    return out


AUDIT_SHOW = 8   # most corrections shown in full on the daily audit line


def audit_line(db: DB, since: float) -> str:
    """The self-efficiency audit's line: each correction since `since` and its class fix, and the
    repeated instructions with the most repeated one; '' with none."""
    got = [r for r in _records(db) if float(r.get("ts") or 0) >= since]
    if not got:
        return ""
    def fixed(r: dict) -> str:
        fix = r.get("fix") or ""
        if not fix and r.get("refused"):
            return f"none (refused: same class as {r['refused']})"
        return f"class fix {fix}" if fix.startswith("#") else "none (reason given)" if fix == "reason" \
            else "none (not a correction)" if fix == "not" else "none"
    return (f"corrections from the user or a chat: {len(got)}, {sum(str(r.get('fix') or '').startswith('#') for r in got)} "
            "with a class fix: " + "; ".join(f"#{r['msg']} ({r.get('why')}) {fixed(r)}" for r in got[:AUDIT_SHOW])
            + (f"; and {len(got) - AUDIT_SHOW} more" if len(got) > AUDIT_SHOW else "") + _repeat_clause(db, since))


def repeat_summary(db: DB, since: float) -> dict:
    """The repeated instructions flagged since `since`: {count, top_sentence (<=60 chars, as first
    said), top_count, first_id}; count 0 and the rest empty or None with none."""
    got = [r for r in _records(db) if float(r.get("ts") or 0) >= since]
    by: dict[int, int] = {}
    for r in got:
        if m := re.fullmatch(r"repeats #(\d+)", str(r.get("why") or "")):
            by[int(m.group(1))] = by.get(int(m.group(1)), 0) + 1
    if not by:
        return {"count": 0, "top_sentence": "", "top_count": 0, "first_id": None}
    top, k = max(by.items(), key=lambda x: (x[1], -x[0]))
    later = [int(r["msg"]) for r in got if r.get("why") == f"repeats #{top}"][-1]
    text = {r["id"]: r["text"] for r in db.q("SELECT id, text FROM messages WHERE id IN (?,?)", (top, later))}
    pairs = [(len(set(a) & set(b)) / len(set(a) | set(b)), " ".join(a))
             for a in sentences(text.get(top, "")) for b in sentences(text.get(later, ""))]
    said = max(pairs)[1] if pairs else ""   # the sentence as first said
    return {"count": sum(by.values()), "top_sentence": said[:60], "top_count": k, "first_id": top}


def _repeat_clause(db: DB, since: float) -> str:
    """'; repeated instructions, 24 h: N (top: "<sentence>" xK, first #id)', or ''."""
    s = repeat_summary(db, since)
    if not s["count"]:
        return ""
    return (f"; repeated instructions, 24 h: {s['count']} (top: "
            + (f'"{s["top_sentence"]}" ' if s["top_sentence"] else "") + f"x{s['top_count']}, first #{s['first_id']})")


def _norm_effort(v) -> str:
    low = " ".join(str(v or "").lower().replace("_", "-").split())
    return _canonical_effort(low) if low in (*EFFORTS, "extra-high", "extra high") else low


def _model_ok(claimed: str, used: str) -> bool:
    a, b = claimed.lower().strip(), used.lower().strip()
    return a in b or b in a


def _result_run_id(v) -> int | None:
    m = re.fullmatch(r"\s*#?(\d+)\s*", str(v)) if isinstance(v, (int, str)) and not isinstance(v, bool) else None
    return int(m.group(1)) if m else None


MODEL_FAMILY_MIN_LEN = 3   # shortest word that can distinguish a model family


def _llm_families(db: DB) -> frozenset:
    """The model family words the harness knows: from the price table, the providers' tier defaults and
    every model this project's runs recorded (so a provider's new model counts once it has run)."""
    from . import localspend, project   # lazily: both import more of the runtime
    ids = [*localspend.PRICES, *(t.get("model") for prov in project.DEFAULT_CONFIG["providers"].values()
                                 for t in (prov.get("tiers") or {}).values() if isinstance(t, dict)),
           *(r["model"] for r in db.q("SELECT DISTINCT model FROM runs WHERE model IS NOT NULL AND model != ''"))]
    return frozenset(w for i in ids for w in re.findall(r"[a-z]+", str(i or "").lower())
                     if len(w) >= MODEL_FAMILY_MIN_LEN and w not in _NOT_FAMILY)


def _names_llm(value: str, families: frozenset) -> bool:
    """Whether `value` names an LLM or provider model (not a deliverable's own model, such as a video model)."""
    low = value.lower()
    return bool(_MODEL.search(low)) or any(w in families for w in re.findall(r"[a-z]+", low))


def check_claims(db: DB, result, run_id: int | None) -> tuple:
    """(result, lines): a worker's result rows that name an LLM model (LLM_KEY, or `model` when it names an
    LLM or provider model: a video model under `model` is the deliverable's) or an `effort`, given what the
    run used, read from its runs row. The hand-off's `metrics` speak for its own run (`run_id`) unless they name a
    `run`; a dict row of CLAIM_KEYS (a list, or a dict of rows such as `cells`) is checked only when it
    names its `run`. Each checked row gets `used` {model, effort} (the metrics: `metrics_used`); each mismatch a line, also kept in
    the result's `claim_mismatch`. A run with no record of the field is unknown, never a mismatch."""
    if not isinstance(result, dict):
        return result, []
    rows: list[tuple[str, dict, int | None]] = []
    if isinstance(result.get("metrics"), dict):
        rows.append(("metrics", result["metrics"], _result_run_id(result["metrics"].get("run", run_id))))
    for key in CLAIM_KEYS:
        got = result.get(key)
        items = got.items() if isinstance(got, dict) else enumerate(got) if isinstance(got, list) else ()
        for name, row in items:
            if isinstance(row, dict) and "run" in row:
                rows.append((f"{key}[{name!r}]" if isinstance(name, str) else f"{key}[{name}]", row, _result_run_id(row["run"])))
    said = lambda r, k: isinstance(r.get(k), str) and bool(r[k].strip())
    families = _llm_families(db) if any(rid and said(r, "model") for _, r, rid in rows) else frozenset()
    llm = lambda r: [k for k in (LLM_KEY, "model") if said(r, k) and (k == LLM_KEY or _names_llm(r[k], families))]
    rows = [(w, r, rid) for w, r, rid in rows if rid and (said(r, "effort") or llm(r))]
    if not rows:
        return result, []
    have = {int(r["id"]): r for r in db.q(f"SELECT id, model, effort FROM runs WHERE id IN "
                                          f"({','.join('?' * len(rows))})", [rid for _, _, rid in rows])}
    lines = []
    result = dict(result)
    for where, row, rid in rows:
        run = have.get(rid)
        used = {"model": str(run["model"] or "") if run else "", "effort": str(run["effort"] or "") if run else ""}
        if where == "metrics":   # beside them: `metrics` stays name -> value for its readers (trend)
            result["metrics_used"] = used
        else:
            row["used"] = used
        bad = []
        if said(row, "effort") and used["effort"] \
                and _norm_effort(row["effort"]) != _norm_effort(used["effort"]):
            bad.append(f"effort {row['effort']!r}, run #{rid} recorded {used['effort']!r}")
        bad += [f"{k} {row[k]!r}, run #{rid} recorded {used['model']!r}" for k in llm(row)
                if used["model"] and not _model_ok(row[k], used["model"])]
        if bad:
            lines.append(f"result check: {where} claims " + " and ".join(bad)
                         + ": the row reports a run that did not use what it names; correct it or rerun")
    if lines:
        result["claim_mismatch"] = lines
    return result, lines


# Corrected facts: a memory entry starting 'Correction (user msg #N)' (project.CORRECTION_PREFIX) states the
# right value and, after 'not', 'never', 'instead of', 'rather than', 'no longer' or 'retires', the wrong one ("the
# coordinator runs at xhigh effort, not low"). Its key claim (`claim`: content words of the right part as its
# topic; anchors such as model names, effort levels, config keys and aliases; the wrong part's anchors, or
# its own words when it has none) is stored at memory_add (CLAIMS_KEY). `repeated` finds a spec or ask that
# restates the wrong value on the same topic within CLAIM_DAYS: the wrong anchor (or every wrong word) is
# in it, at least TOPIC_MIN topic words too, and not the right value of the same kind (a text naming both
# is about the change). No wrong part parsed, no hit: a false hit costs a refused ask or a wrong note.
CLAIMS_KEY = "corrected_facts"   # kv: {memory entry name: claim}
CLAIMS_KEEP = 200
CLAIM_DAYS = 30
TOPIC_MIN = 2
CLAIM_WRONG_WORDS = 4   # a wrong part with more words than this is prose, not a value
CLAIM_SPAN = 4   # consecutive words of a wrong phrase a text restates (all of a shorter one; a one-word phrase never matches, it is a common word)
_EFFORT_LEVELS = ("low", "medium", "high", "xhigh", "max")
_WRONG = re.compile(r"\b(?:not|never|instead of|rather than|no longer|isn't|aren't|wasn't|weren't|retires)\s+"
                    r"([^.;:,()\n]+)", re.I)
_WRONG_END = re.compile(r"\s+(?:but|and|so|as|because|which|while)\s+", re.I)
_TOK = re.compile(r"[a-z0-9][a-z0-9._#/-]*")
_VALUE_KINDS = ("effort", "model")   # anchor kinds that are a value; the rest (keys, aliases, ids) name a subject
ANCHOR_CONTEXT = 3   # tokens on either side of a value that can name its kind
_HEAD = re.compile(r"^\s*Correction \(user msg #(\d+)\)\s*:?\s*", re.I)


def _anchors(text: str, spans: list[tuple[int, int]] = ()) -> tuple[set[str], set[str]]:
    """(anchors outside `spans`, anchors inside them): 'effort:<level>' for an effort level beside the
    word effort (or xhigh), 'model:<name>' for a model-like name, and reask's keys, aliases and ids."""
    from . import reask, relay
    low = (text or "").lower()
    toks = [(m.group().rstrip("._-/"), m.start()) for m in _TOK.finditer(low)]
    out, inside = set(), set()
    for i, (t, at) in enumerate(toks):
        near = [x for x, _ in toks[max(0, i - ANCHOR_CONTEXT):i + ANCHOR_CONTEXT + 1]]
        found = set()
        if t in _EFFORT_LEVELS and (t == "xhigh" or any(x.startswith("effort") for x in near)):
            found.add(f"effort:{t}")
        elif relay._PIN_TERM.match(t):
            found.add(f"model:{t}")
        else:
            found |= reask.anchors(t)
        (inside if any(a <= at < b for a, b in spans) else out).update(found)
    return out, inside


def claim(text: str) -> dict | None:
    """A Correction entry's key claim: {"msg", "topic", "right", "wrong", "wrong_words", "phrases"}, or None when
    `text` is no Correction (`phrases`: the wrong phrases as lowercase words; `wrong_words` only marks a claim that
    names no anchored value, for claims stored before `phrases`) or names no wrong value."""
    from . import reask
    head = _HEAD.match(text or "")
    if not head:
        return None
    body = text[head.end():]
    spans, phrases = [], []
    for m in _WRONG.finditer(body):
        part = _WRONG_END.split(m.group(1))[0]
        spans.append((m.start(), m.start(1) + len(part)))
        phrases.append(" ".join(_TOK.findall(part.lower())))
    if not spans:
        return None
    right, wrong = _anchors(body, spans)
    if any(r.startswith("effort:") for r in right):   # 'xhigh effort, not low': the wrong level needs no 'effort'
        wrong |= {f"effort:{t}" for a, b in spans for t in _TOK.findall(body[a:b].lower()) if t in _EFFORT_LEVELS}
    wrong_text = " ".join(body[a:b] for a, b in spans)
    right_text = "".join(body[b:a] for (_, b), (a, _) in zip([(0, 0)] + spans, spans + [(len(body), 0)]))
    plain = lambda ws: {w for w in ws if not re.search(r"\d|[.:/#]", w) and w not in _EFFORT_LEVELS}
    topic = plain(reask.words(right_text))
    wrong_words = plain(reask.words(wrong_text)) - topic
    wrong -= right
    if not wrong and not 0 < len(wrong_words) <= CLAIM_WRONG_WORDS:
        return None
    return {"msg": int(head.group(1)), "topic": sorted(topic), "right": sorted(right), "wrong": sorted(wrong),
            "wrong_words": [] if wrong else sorted(wrong_words), "phrases": [] if wrong else phrases}


def remember(db: DB, name: str, text: str, now: float | None = None) -> dict | None:
    """Store the key claim of Correction entry `name` (None when it has none)."""
    c = claim(text)
    if c:
        rec = db.kv(CLAIMS_KEY, {}) or {}
        rec[name] = {**c, "ts": time.time() if now is None else now}
        db.set_kv(CLAIMS_KEY, dict(sorted(rec.items(), key=lambda kv: kv[1].get("ts", 0))[-CLAIMS_KEEP:]))
    return c


def contradicts(c: dict, text: str) -> str:
    """The wrong value of claim `c` that `text` restates on the same topic ('' when it does not)."""
    from . import reask
    words, have = reask.words(text), set().union(*_anchors(text))
    topic = set(c.get("topic") or ())
    subject = {r for r in c.get("right") or () if r.split(":", 1)[0] not in _VALUE_KINDS}
    on_topic = len(topic & words) + len(subject & have)
    wrong = set(c.get("wrong") or ()) & have
    # A model name, key or alias is specific: one topic word with it is enough; a level or plain word needs more.
    need = 1 if any(w.split(":", 1)[0] not in ("effort",) for w in wrong) else TOPIC_MIN
    if not (topic or subject) or on_topic < min(need, len(topic) + len(subject)):
        return ""
    if wrong:
        kinds = {w.split(":", 1)[0] for w in wrong}
        right = {r for r in c.get("right") or () if r.split(":", 1)[0] in kinds}
        if right and right <= have:   # names the right value too: about the change
            return ""
        return ", ".join(sorted(w.split(":", 1)[1] for w in wrong))
    have_text = " " + " ".join(_TOK.findall((text or "").lower())) + " "
    for phrase in c.get("phrases") or ():   # the wrong phrase itself or a span of it, never one common word
        toks = phrase.split()
        size = min(CLAIM_SPAN, len(toks))
        for at in range(len(toks) - size + 1) if size > 1 else ():
            span = " ".join(toks[at:at + size])
            if f" {span} " in have_text:
                return span
    return ""


CORRECTION_LINE_MAX = 240   # longest correction entry quoted in a refusal


def repeated(p, text: str, now: float | None = None) -> str:
    """A Correction entry of the last CLAIM_DAYS whose wrong value `text` restates: 'memory [name]
    (correction of user msg #N, which corrected '<value>'): "<entry>"', or ''."""
    from .project import CORRECTION_PREFIX, _stamp_ts
    if not (text or "").strip():
        return ""
    since = (time.time() if now is None else now) - CLAIM_DAYS * DAY
    stored = p.db.kv(CLAIMS_KEY, {}) or {}
    for e in reversed(p._memory_entries()):
        if not e["body"].startswith(CORRECTION_PREFIX) or _stamp_ts(e["created"]) < since:
            continue
        c = stored.get(e["name"])
        if not c or (c.get("wrong_words") and "phrases" not in c):   # kept before claims stored their phrases
            c = claim(e["body"])
        hit = contradicts(c, text) if c else ""
        if hit:
            line = " ".join(e["body"].split())
            line = line if len(line) <= CORRECTION_LINE_MAX else line[:CORRECTION_LINE_MAX - len("...")].rstrip() + "..."
            return f"memory [{e['name']}] (user msg #{c['msg']} corrected '{hit}'): \"{line}\""
    return ""
