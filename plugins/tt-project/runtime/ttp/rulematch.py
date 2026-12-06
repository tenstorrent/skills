"""Older rules a user message overrides: the memory entries, charter items, config keys and code constants
that speak on the same topic, listed the day the user says it so they are retired or rewritten the same day.

`older(p, db, text)` returns [{where: memory|charter|config|code, name, line, value}], at most MAX.
Topic words are the message's subject words (correction.ask_words, stemmed, the project's common talk
dropped); a memory entry or charter item matches by half the topic words (two at least) or a shared anchor, with
change wording. A config key or UPPER_SNAKE constant needs change wording or a value directly assigned to its name
(a constant can also take its second topic signal from a matched memory name or a nearby duration); a value alone
never matches. A shared host, project or model alias (`alias:` anchor) flags only when a sentence naming it uses a
change or end word (`_names_change`).
A number, date, time, size, amount or id ('2026', '24 h', '100M', 'msg-12', '#7') is no topic term or anchor, an
alias alone does not match, and a memory or charter row shows the shared term as its value. Durations are normalised to seconds (`durations`), so 'an hour', '60 min' and '3600 s'
name one value. `note` runs where correction.flag reads a message and stores kv `rulematch:<msg id>`;
`digest_lines` shows it for OPEN_S, the window to retire or rewrite them. `ttp rule-gone` (`gone`, `remaining`)
re-runs the sources for the old value in every unit; once none remains it stores kv `rulematch:<msg id>:gone`,
the digest line closes, and a rule still there after OVERDUE_S reads 'overdue'.
"""
from __future__ import annotations

import json
import re
import subprocess
import time
from pathlib import Path

from . import correction, prompts, reask, relay, rulecite

KV = "rulematch:"   # + message id: {"msg", "items": [older()'s rows]}
GONE = ":gone"   # kv rulematch:<msg id>:gone {"ts"}: the rule is gone
CHECKED = "rulematch-checked:"   # + message id: {"at", "left"}: the last overdue check of a message's rules
CHECK_S = 3600
MATCHER = 6   # bump when older() changes: each stored record is re-matched once by the new matcher
MAX = 5
OPEN_S = 48 * 3600
OVERDUE_S = 24 * 3600
NEAR = 4   # words either side of a duration that it is the time of
_SUFFIX = {"MIN": 60, "MINS": 60, "MINUTES": 60, "H": 3600, "HOURS": 3600, "D": 86400, "DAYS": 86400}   # a name's unit, else seconds
_UNITS = {"s": 1, "m": 60, "h": 3600, "d": 86400}   # by the unit's first letter
_WORD_UNIT = r"seconds?|secs?|minutes?|mins?|hours?|hrs?|days?"
_A_UNIT = r"minutes?|mins?|hours?|hrs?|days?"   # not 'a second', the ordinal
_DURATION = re.compile(rf"\b(\d+(?:\.\d+)?)\s*({_WORD_UNIT}|[shd]|(?-i:m))\b|\b(an?|one)\s+({_A_UNIT})\b", re.I)   # 'a' or 'an' only before a whole unit word
_CONST = re.compile(r"^\s*([A-Z][A-Z0-9]*(?:_[A-Z0-9]+)+)\s*(?::[^=]+)?=\s*(.+?)\s*(?:#.*)?$")
_NAME_IN_TEXT = re.compile(r"\b[A-Z][A-Z0-9]*(?:_[A-Z0-9]+)+\b")


def durations(text: str) -> set[int]:
    """The durations `text` names, in seconds: 'an hour', '60 min', '3600 s' -> {3600}."""
    return {_sec(m) for m in _DURATION.finditer(text or "")}


def _sec(m: re.Match) -> int:
    n, u, _, w = m.groups()
    return round(float(n or 1) * _UNITS[(u or w)[0].lower()])


def _timed(text: str) -> list[tuple[int, set[str]]]:
    """Each duration `text` names, in seconds, with the words within NEAR words of it (what it is the time of)."""
    return [(_sec(m), _words(" ".join(re.findall(r"[\w-]+", text[:m.start()])[-NEAR:] + re.findall(r"[\w-]+", text[m.end():])[:NEAR])))
            for m in _DURATION.finditer(text or "")]


_ID_REF = re.compile(r"(msgs?|message|tasks?|runs?|ask|issue|note|user|id|no|pst|pdt|utc|cet|gmt|ms|jan|feb|mar|apr|may|jun|jul"
                     r"|aug|sep|oct|nov|dec)[-_:.]\d[\w:.-]*", re.I)   # an id or date word, a separator, digits


def _numeric(tok: str) -> bool:
    """Whether a word or alias is only a number, date, time, size, amount or id: it starts with a digit, '$' or '#'
    ('2026', '24h', '$8000', '#12'), or is an id or date word then digits ('msg-12', 'nov-28').
    A letter-digit mix such as 't3k' or 'h100' is an alias."""
    return bool(re.match(r"[$#]?\d", tok) or _ID_REF.fullmatch(tok))


def _words(text: str) -> set[str]:
    return {reask._stem(w) for w in correction.ask_words(text) if not _numeric(w) and not re.fullmatch(_WORD_UNIT, w)}


def _anchors(text: str) -> set[str]:
    """reask.anchors without task ids and numeric aliases."""
    return {a for a in reask.anchors(text) if not a.startswith("task:") and not (a.startswith("alias:") and _numeric(a[6:]))}


def _topic(db, text: str) -> set[str]:
    return _words(text) - {reask._stem(w) for w in correction._common(db)}


def _same_topic(said: set[str], anc: set[str], item: str) -> tuple[int, set[str], set[str]]:
    """(the topic words `item` shares with the message, 0 when it is not on its topic; those words; shared anchors).
    An alias's own words count once: a shared alias needs another shared word; a shared key or PR does not."""
    words, both = said & _words(item), anc & _anchors(item)
    rest = words - _words(" ".join(a[6:] for a in both if a.startswith("alias:")))
    near = (len(words) >= 2 and len(words) >= 0.5 * len(said) or bool(rest and both)
            or any(not a.startswith("alias:") for a in both))
    return (max(len(words), 1) if near else 0), words, both


def _value(text: str, words: set[str], both: set[str]) -> str:
    """The shared term as `text` writes it: an anchor, else the longest shared topic word."""
    low = text.lower()
    for a in sorted(both):
        i = low.find(a.partition(":")[2])
        if i >= 0:
            return text[i:i + len(a.partition(":")[2])]
    for w in sorted(words, key=lambda w: (-len(w), w)):
        if m := re.search(rf"\b{re.escape(w)}\w*", text, re.I):
            return m.group(0)
    return rulecite._clip(text, 60)


_REPORT = re.compile(r"\b(?:measur\w*|observ\w*|record(?:ed|ing|s)?|report(?:s|ed)?)\b", re.I)
_CHANGE = re.compile(r"\bno longer\b|\binstead of\b|\breplac(?:e|es|ed|ing)\b|\bdrop(?:s|ped|ping)?\b|\blifted\b"
                     r"|\bchang(?:e|es|ed|ing)\b|\bset\b|\bwrong\b|\blower\b|\bincreas(?:e|es|ed|ing)\b|\btoo (?:long|short)\b"
                     r"|\bmake\b(?=[^.;!?\n]*\d)|\bhand(?:s|ed)? (?:it |them )?back\b|\bnot\b[^.;!?\n]*\banymore\b", re.I)


def _reported(clause: str, value: str) -> bool:
    """Whether a report verb in this clause describes `value`, rather than a report noun beside it."""
    for m in _REPORT.finditer(clause):
        word = m.group(0).casefold()
        if word in ("measurement", "measurements", "observation", "observations"):
            continue
        before = clause[:m.start()].rstrip().casefold()
        after = clause[m.end():].lstrip()
        if word in ("report", "record") and not re.match(rf"{re.escape(value)}\b", after, re.I):
            continue
        if word == "reports" and not before.endswith(value.casefold()):
            continue
        return True
    return False


# Known gaps (accepted):
# - Recall first: a status or measurement report naming an alias may still match
#   ('orion is dropping 3 packets', 'since we changed the cable, 3 orion drops').
#   The coordinator closes such a line with `ttp rule-gone --keep`.
# - Some nouns that look like report verbs hide an order in their clause: 'records',
#   'recording', 'observer', 'measures'. For example, 'change the records retention
#   to 14 days' does not match.
# - The detector is advisory only: a missed match never blocks work. Do not add more
#   word heuristics; change the design instead.
def _names_change(text: str, value: str) -> bool:
    """Whether `value` is the object of a change or the subject of a change predicate."""
    for sentence in re.split(r"(?<=[.;!?])\s+|\n+", text or ""):
        values = list(re.finditer(re.escape(value), sentence, re.I))
        for change in _CHANGE.finditer(sentence):
            phrase = change.group(0).casefold()
            status = phrase in ("wrong", "too long", "too short")
            participle = bool(re.fullmatch(r"(?:replac|chang|dropp?|lift|lower|increas)(?:ed|ing)|set", phrase))
            for v in values:
                left = max(sentence.rfind(",", 0, v.start()), sentence.rfind(";", 0, v.start())) + 1
                right = min((i for i in (sentence.find(",", v.end()), sentence.find(";", v.end()))
                             if i >= 0), default=len(sentence))
                clause = sentence[left:right]
                if _reported(clause, value):
                    continue
                if phrase in ("no longer", "instead of") or "anymore" in phrase:
                    if left <= change.start() and change.end() <= right:
                        return True
                    continue
                if change.start() < v.start():
                    return True
                if v.end() <= change.start() and (status or phrase.endswith("ing")):
                    return True
                between = sentence[v.end():change.start()]
                passive = re.fullmatch(r"\s+(?:is|are|was|were|be|been|being|should be|must be)\s+", between)
                if passive and (participle or "back" in phrase):
                    return True
    return False


def _rule_change(text: str, name: str, words: set[str]) -> bool:
    """Change evidence in the sentence naming the item, or naming its topic when its literal name is absent."""
    terms = (name,) if name.casefold() in text.casefold() else words
    return any(_names_change(text, term) for term in terms)


def _alias_match(text: str, said: set[str], anc: set[str], item: str) -> tuple[int, str]:
    """(`_same_topic` count, shared term) when the sentence sharing that term changes or ends it, else 0."""
    n, words, both = _same_topic(said, anc, item)
    value = _value(item, words, both)
    if n and _replacement(text, value, assignment=True):
        return n, value
    return (n if n and _names_change(text, value) else 0), value


def _seconds(v) -> int | None:
    """A config value or constant's number as seconds, None when it is not a plain number."""
    try:
        return round(float(str(v).replace("_", "")))
    except (ValueError, OverflowError):   # not a number, or inf
        return None


def _flat(d: dict, pre: str = "") -> list[tuple[str, object]]:
    return [kv for k, v in d.items() for kv in (_flat(v, f"{pre}{k}.") if isinstance(v, dict) else [(pre + k, v)])]


def _constants(p, cfg: dict, ref: str | None = None, pat: str = r"^\s*[A-Z][A-Z0-9]*(_[A-Z0-9]+)+\s*(:[^=]+)?=",
               files: tuple = ("*.py",)) -> list[tuple[str, str, str]]:
    """(file:line, NAME, value) of the UPPER_SNAKE assignments in the project's repo at `ref` (its base ref)."""
    ref = ref or str((cfg.get("delivery") or {}).get("base_ref") or "HEAD")
    try:
        r = subprocess.run(["git", "grep", "-nE", pat, ref, "--", *files],
                           cwd=p.root, capture_output=True, text=True, timeout=20)
    except (OSError, subprocess.SubprocessError):
        return []
    out = []
    for line in r.stdout.splitlines():
        where, _, rest = line.removeprefix(ref + ":").partition(":")
        num, _, code = rest.partition(":")
        if m := _CONST.match(code):
            out.append((f"{where}:{num}", m.group(1), m.group(2)))
    return out


def _replacement(text: str, name: str, assignment: bool = False) -> bool:
    """Whether `name` gets a new value; `assignment` excludes numeric shorthand such as `key 30 min`."""
    key = rf"(?<![\w.]){re.escape(name)}(?![\w.])"
    operator = r"=|to" if assignment else r"=|to|is"
    for sentence in re.split(r"(?<=[.;!?])\s+|\n+", text or ""):
        for clause in re.split(r"[,;]", sentence):
            if re.search(rf"{key}\s+(?:{operator})\s+(?!currently\b)\S+", clause, re.I) \
                    and not _reported(clause, name):
                return True
            if not assignment and re.search(rf"{key}\s+\d", clause, re.I) and not _reported(clause, name):
                return True
    return False


def older(p, db, text: str, cap: int | None = MAX) -> list[dict]:
    """The older rules on `text`'s topic, most shared words first, at most `cap`."""
    said, anc, timed = _topic(db, text), _anchors(text), _timed(text)
    if not said:
        return []
    cfg, found, named = p.config(), [], set()
    for e in p._memory_entries():
        n, value = _alias_match(text, said, anc, e["body"])
        if n:
            found.append((n, {"where": "memory", "name": e["name"], "line": rulecite._clip(e["body"]), "value": value}))
            named |= set(_NAME_IN_TEXT.findall(e["body"]))
    try:
        charter = p.charter_path.read_text()
    except OSError:
        charter = ""
    for head, body in prompts.charter_sections(charter):
        user_only = head[3:].strip().lower().startswith("restriction")
        for item in rulecite._items(body) if head else []:
            n, value = _alias_match(text, said, anc, item)
            if n:
                found.append((n, {"where": "charter", "name": f"{head[3:].strip()}: {rulecite._clip(item, 40)}",
                                  "line": rulecite._clip(item) + (" (user-only: change only by the user's word)"
                                                                  if user_only else ""), "value": value}))
    for key, v in _flat(cfg):
        words = said & ({reask._stem(w) for w in re.split(r"[._]", key)} | _words(key))
        dur, shared = any(s == _seconds(v) and words & near for s, near in timed), len(words)
        replacement = _replacement(text, key)
        if shared and (shared >= 2 or dur or replacement) and (_rule_change(text, key, words) or replacement):   # a named value change, not merely the same topic
            n = shared + 2 * dur
            found.append((n, {"where": "config", "name": key, "line": f"{key} = {json.dumps(v)}", "value": str(v)}))
    for loc, name, v in _constants(p, cfg):
        words = said & ({reask._stem(w) for w in name.lower().split("_")} | _words(name))
        dur, shared = any(s == _seconds(v) and words & near for s, near in timed), len(words)
        n = shared + (name in named) + 2 * dur
        replacement = _replacement(text, name)
        if shared and (shared >= 2 or name in named or dur or replacement) and (_rule_change(text, name, words) or replacement):
            found.append((n, {"where": "code", "name": name, "line": f"{loc} {name} = {v}",
                                                "value": v}))
    return [x for _, x in sorted(found, key=lambda f: -f[0])[:cap]]


_QUOTED_USER = re.compile(rf'^\s*(?:User \(verbatim\)|{re.escape(relay.VERBATIM)})\s*:\s*'
                          rf'("(?:\\.|[^"\\])*")(?P<context>.*)', re.I | re.S)


def _verbatim(text: str, context: str | None) -> str:
    """Only the user's quoted words for matching; trailing wrapper text is relayer context."""
    own = relay.split(text, context)[0]
    if m := _QUOTED_USER.match(own):
        try:
            return json.loads(m.group(1))
        except json.JSONDecodeError:
            pass
    part = relay._VERBATIM_PART.search(own)
    return part.group(1).strip() if part else own


def note(db, m: dict) -> None:
    """Store the older rules the inbound user message `m` overrides (once per message); never raises."""
    if m.get("direction", "in") != "in" or db.kv(KV + str(m["id"])) is not None:
        return
    try:
        from .project import Project
        items = older(Project(Path(db.path).parent.parent), db, _verbatim(m.get("text") or "", m.get("context")))
    except Exception:
        return
    db.set_kv(KV + str(m["id"]), {"msg": int(m["id"]), "items": items, "matcher": MATCHER})   # kept even with none: one look per message


def _secs(name: str, v) -> int | None:
    """A value's seconds by its name's unit suffix (HOLD_MIN = 5 -> 300), None when it is no plain number."""
    try:
        return round(float(str(v).strip("'\" ").replace("_", "")) * _SUFFIX.get(re.split(r"[._]", name.upper())[-1], 1))
    except (ValueError, OverflowError):
        return None


def _tip(p, cfg: dict) -> str:
    """The push branch's tip when it exists in the repo, else the base ref."""
    d = cfg.get("delivery") or {}
    for ref in (d.get("push_branch"), d.get("base_ref"), "HEAD"):
        if ref and subprocess.run(["git", "rev-parse", "-q", "--verify", str(ref)], cwd=p.root, capture_output=True).returncode == 0:
            return str(ref)
    return "HEAD"


def remaining(p, old: str | None = None, name: str | None = None, items: list | None = None) -> list[str]:
    """Where the rule still stands, as 'where name: line': `items` (older()'s rows) checked as recorded, else
    every place that holds `old`: a memory entry or charter line naming it (in any unit), a config value or a code
    constant (a duration only beside `name`) or an env default the repo carries, at the push branch's tip."""
    cfg, ref = p.config(), _tip(p, p.config())
    consts = _constants(p, cfg, ref)
    if items is not None:
        mem = {e["name"]: e["body"] for e in p._memory_entries()}
        try:
            charter = " ".join(p.charter_path.read_text().split())
        except OSError:
            charter = ""
        flat = dict(_flat(cfg))
        here = {"memory": lambda i: str(i["value"]) in mem.get(i["name"], ""),
                "charter": lambda i: i["name"].partition(": ")[2].rstrip("…") in charter,
                "config": lambda i: str(flat.get(i["name"])) == str(i["value"]),
                "code": lambda i: any(n == i["name"] and v == i["value"] for _, n, v in consts)}
        return [f"{i['where']} {i['name']}: {i['line']}" for i in items if here.get(i["where"], lambda _: True)(i)]
    needle, dur, out = (old or "").strip().casefold(), durations(old or ""), []
    if not needle:
        return []
    def hit(text: str) -> bool:
        return needle in text.casefold() or bool(dur & durations(text))
    out += [f"memory {e['name']}: {rulecite._clip(e['body'])}" for e in p._memory_entries() if hit(e["body"])]
    try:
        out += [f"charter: {rulecite._clip(l)}" for l in p.charter_path.read_text().splitlines() if hit(l)]
    except OSError:
        pass
    key = (name or "").casefold()   # a duration in config or code counts only beside the name it was set under
    env = _constants(p, cfg, ref, r"^\s*[A-Z][A-Z0-9]*(_[A-Z0-9]+)+=", (":(exclude)*.py",))
    out += [f"config {k} = {json.dumps(v)}" for k, v in _flat(cfg) if not isinstance(v, bool)
            and (str(v).casefold() == needle or (key and key in k.casefold() and _secs(k, v) in dur))]
    out += [f"{kind} {n}: {loc} = {v}" for kind, rows in (("code", consts), ("env", env)) for loc, n, v in rows
            if v.strip("'\" ").casefold() == needle or (name == n and _secs(n, v) in dur)]
    return out


def _rematch(db, rec: dict) -> dict:
    """`rec` keeping only the items the current matcher still finds for its message (as it finds them now), and those
    that stand nowhere now, as stored (so `gone` still marks them), written back once with its age kept; a record left with no items is closed."""
    if rec.get("matcher") == MATCHER or not rec.get("items"):
        return rec
    try:
        from .project import Project
        p = Project(Path(db.path).parent.parent)
        m = db.one("SELECT text, context FROM messages WHERE id=?", (rec["msg"],))
        if m is None:
            return rec
        found, had = older(p, db, _verbatim(m["text"] or "", m["context"]), cap=None), {(i["where"], i["name"]) for i in rec["items"]}
        nowhere = [i for i in rec["items"] if not _numeric(str(i["value"])) and not remaining(p, items=[i])]
        out = {(i["where"], i["name"]) for i in nowhere}
        keep = [i for i in found if (i["where"], i["name"]) in had - out] + nowhere
    except Exception:
        return rec
    rec = {**rec, "items": keep, "matcher": MATCHER}
    db.x("UPDATE kv SET value=? WHERE key=?", (json.dumps({k: v for k, v in rec.items() if k != "ts"}), KV + str(rec["msg"])))
    return rec


def gone(p, db, msg: int | None = None, old: str | None = None, name: str | None = None,
         keep: str | None = None) -> list[str] | None:
    """Close a message's false match with `keep`, else check its recorded rules (or `old`) and close those gone.
    None: no rules are recorded for `msg`, nothing is marked."""
    rec = db.kv(KV + str(msg)) if msg is not None else None
    rec = _rematch(db, rec) if rec is not None else None
    if msg is not None and rec is None:
        return None
    if keep is not None:
        db.set_kv(KV + str(msg) + GONE, {"ts": time.time(), "keep": keep})
        return []
    left = remaining(p, items=rec.get("items", [])) if rec is not None else remaining(p, old, name)
    if msg is not None and not left and db.kv(KV + str(msg) + GONE) is None:
        db.set_kv(KV + str(msg) + GONE, {"ts": time.time()})
    return left


def _records(db, now: float) -> list[dict]:
    return [_rematch(db, {**json.loads(r["value"] or "{}"), "ts": r["ts"]}) for r in db.q(
        "SELECT value, ts FROM kv WHERE key LIKE ? AND key NOT LIKE ? AND ts>=? ORDER BY ts", (KV + "%", "%" + GONE, now - OPEN_S))]


def daily_line(db, now: float | None = None) -> str:
    """Rules retired in the last 24 h (the message to its `gone` mark, median hours) and those overdue."""
    now = time.time() if now is None else now
    hours = []
    for r in db.q("SELECT key, value, ts FROM kv WHERE key LIKE ? AND ts>=?", (KV + "%" + GONE, now - OVERDUE_S)):
        if (json.loads(r["value"] or "{}")).get("keep"):
            continue
        m = db.one("SELECT ts FROM messages WHERE id=?", (r["key"].removeprefix(KV).removesuffix(GONE),))
        hours += [(r["ts"] - m["ts"]) / 3600] if m else []
    late = [x for x in _records(db, now) if x.get("items") and now - x["ts"] >= OVERDUE_S and db.kv(KV + str(x["msg"]) + GONE) is None]
    med = f" (median message-to-gone {sorted(hours)[len(hours) // 2]:.1f} h)" if hours else ""
    return f"Rules retired today: {len(hours)}{med}; overdue: {len(late)}"


def digest_lines(db, now: float | None = None) -> list[str]:
    """Course check lines for the open `rulematch:` records, MAX per message; a gone rule closes its lines, a
    rule still there after OVERDUE_S reads 'overdue' with where it stands."""
    now = time.time() if now is None else now
    out = []
    for rec in _records(db, now):
        keep = f"close a false match with `ttp rule-gone --msg {rec['msg']} --keep WHY`"
        if db.kv(KV + str(rec["msg"]) + GONE) is not None:
            continue
        if now - rec["ts"] >= OVERDUE_S and rec.get("items"):
            seen = db.kv(CHECKED + str(rec["msg"]))   # the git greps run once an hour per message, not per digest
            if seen and 0 <= now - float(seen["at"]) < CHECK_S:
                left = seen["left"]
            else:
                from .project import Project
                try:
                    left = gone(Project(Path(db.path).parent.parent), db, msg=rec["msg"]) or []
                except Exception:
                    left = [f"{i['where']} {i['name']}" for i in rec["items"][:MAX]]
                db.set_kv(CHECKED + str(rec["msg"]), {"at": now, "left": left[:MAX]})
            out += [f"- overdue: user msg {rec['msg']} rule still at {'; '.join(x.split(':')[0] for x in left[:MAX])}; "
                    f"{keep}"] if left else []
            continue
        out += [f"- user msg {rec['msg']} may retire: {i['where']} {i['name']} = {i['value']}; retire or rewrite it "
                f"today; {keep}" for i in rec.get("items", [])[:MAX]]
    return out
