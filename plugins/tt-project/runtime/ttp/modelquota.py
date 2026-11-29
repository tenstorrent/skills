"""Per-model quota buckets on the chat endpoint (release flag `glm_quota_alt`, rollout.py; off by default).

A quota 429 (chatbridge.quota_until) on a model, or an answer whose per-model rate-limit or quota header says
none remain, marks that model's bucket empty until its reset, in one account-wide file (~/.tt-project/quota/_models.json,
under a lock) every project on the host reads; an entry past its reset is ignored. The 429 body names a resource
and a window, not a model: the bucket is the model the request asked for.

While the flag is on, no run is dispatched to a model whose bucket is empty: a routed run on the chat provider
takes the first model of the account setting providers.chat.quota_alternates (an ordered list, empty by default;
an entry is a model id, or {"model": id, "tiers": ["light"]} for one that serves only those tiers of run: a malformed
entry is ignored)
that the endpoint serves, is not down (modelrank.down) and whose own bucket has room; with none it starts on the
core provider as before (fallback `quota`). Coordinator, plan, question, review, conclusion and person-facing
(`reply_chat`) runs never take an alternate. A model whose id contains `flash` is taken only once its server
refusals (429/503 given up, rate-limit faults: count()) are under FLASH_MAX of at least FLASH_MIN_CALLS calls.

The x-quota-remaining-llm_* headers give the lowest amount left across the endpoint's hourly, daily and monthly
windows, with no reset: an empty one marks the bucket to the end of the hour. When a longer window ran out, the
next run there takes one 429, whose reset then marks the real end (accepted: one refused call an hour at most).

Each mark also keeps the bucket's empty windows (`empty`: [start, end] pairs, kept EMPTY_S): empty_minutes()
gives the minutes per UTC hour each model's bucket was empty, for the daily GLM-share lines (glmshare.report).
The glm_quota_alt wave judge (glmshare.judge_quota) judges each alternate's tasks in a project against its own
Claude baseline; a worse one is rolled back for that project alone (rollout key `<project>:<model>`, read by
rolled_back_models()), so room() skips it there until `ttp rollout arm glm_quota_alt <project>:<model>`."""

from __future__ import annotations

import re
import time

from . import glmquota

FLAG = "glm_quota_alt"
KEY = "quota_alt"              # the route entry's {"from", "until", "why", "to"?, "n"?}
FILE = "_models"               # glmquota's file key: quota/_models.json
ALT_KEY = "providers.chat.quota_alternates"   # account setting: the ordered alternates list
FLASH_MAX, FLASH_MIN_CALLS = 0.05, 20
COUNT_S = 7 * 86400            # a model's call and refusal counts start over this often
EMPTY_S = 8 * 86400            # a model's empty windows are kept this long (past the 7-day report)
_DUR = re.compile(r"^(?:(\d+)h)?(?:(\d+)m(?!s))?(?:([\d.]+)s)?(?:(\d+)ms)?$")


def served_by(note) -> str:
    """The alternate model the run note says served the run ("" when the primary or another route did)."""
    from . import route
    alt = (route.of(note) or {}).get(KEY)
    return str(alt.get("to") or "") if isinstance(alt, dict) else ""


def _hour_end(now: float) -> float:
    return (int(now) // 3600 + 1) * 3600.0


def _reset(headers, now: float, kind: str = "tokens") -> float:
    """The reset a rate-limit header gives for `kind` (tokens or requests: seconds, `6m0s`, `6ms` or an epoch),
    else the end of this UTC hour."""
    for name in (f"x-ratelimit-reset-{kind}", "x-ratelimit-reset"):
        v = str(headers.get(name) or "").strip()
        if re.fullmatch(r"\d+(\.\d+)?", v):
            s = float(v)
            return s if s > 1e9 else now + s
        if v and (m := _DUR.match(v)) and any(m.groups()):
            h, mi, s, ms = (float(x or 0) for x in m.groups())
            return now + h * 3600 + mi * 60 + s + ms / 1000
    return _hour_end(now)


def mark(model: str, got: dict | None = None, now: float | None = None) -> None:
    """`model`'s bucket is empty until got['reset'] (else the end of this UTC hour; a later mark already there
    stays), with the 429's used/limit."""
    if not model:
        return
    now = time.time() if now is None else now
    got = got or {}
    reset = float(got.get("reset") or 0)
    with glmquota._locked(FILE) as path:
        st = glmquota._read(path)
        m = st.get(model) or {}
        end = max(reset if reset > now else _hour_end(now), float(m.get("until") or 0))
        empty = [w for w in m.get("empty") or [] if w[1] > now - EMPTY_S]
        if empty and empty[-1][1] >= now:
            empty[-1][1] = end   # still empty: the window grows
        else:
            empty.append([now, end])
        st[model] = {**m, "until": end, "at": now, "empty": empty,
                     **{k: int(got[k]) for k in ("used", "limit") if isinstance(got.get(k), (int, float))}}
        glmquota._write(path, st)


def empty_minutes(since: float, now: float, st: dict | None = None) -> dict[str, dict[float, float]]:
    """{model: {UTC hour start: minutes its bucket was empty}} over [since, now), from the marked windows."""
    out: dict[str, dict[float, float]] = {}
    for model, m in (_state() if st is None else st).items():
        for a, b in (m.get("empty") or []) if isinstance(m, dict) else []:
            a, b = max(float(a), since), min(float(b), now)
            while a < b:
                e, hs = _hour_end(a), out.setdefault(model, {})
                hs[e - 3600] = round(hs.get(e - 3600, 0) + (min(b, e) - a) / 60, 1)
                a = e
    return out


def note(model: str, headers, now: float | None = None) -> None:
    """An answer's per-model rate-limit headers (x-ratelimit-remaining-* or the endpoint's x-quota-remaining-llm_*):
    none left marks `model`'s bucket empty until their reset."""
    if headers is None or not model:
        return
    h = {str(k).lower(): str(v).strip() for k, v in headers.items()}
    resets = [_reset(h, time.time() if now is None else now, kind) for kind in ("tokens", "requests")
              if any(re.fullmatch(r"-?\d+", v) and int(v) <= 0 for v in
                     (h.get(f"x-ratelimit-remaining-{kind}", ""), h.get(f"x-quota-remaining-llm_{kind}", "")))]
    if resets:
        mark(model, {"reset": max(resets)}, now)


def count(model: str, calls: int, refusals: int, now: float | None = None) -> None:
    """Add a finished chat run's calls and server refusals to `model`'s counts (the flash rule)."""
    if not model or calls <= 0:
        return
    now = time.time() if now is None else now
    with glmquota._locked(FILE) as path:
        st = glmquota._read(path)
        m = st.get(model) or {}
        c = m.get("calls") if now - float((m.get("calls") or {}).get("since") or 0) < COUNT_S else None
        c = c or {"since": now, "n": 0, "refused": 0}
        st[model] = {**m, "calls": {**c, "n": c["n"] + calls, "refused": c["refused"] + refusals}}
        glmquota._write(path, st)


def _state() -> dict:
    return glmquota._read(glmquota._file(FILE))


def until(model: str, now: float | None = None, st: dict | None = None) -> float:
    """When `model`'s bucket refills, or 0 when it has room."""
    now = time.time() if now is None else now
    t = float(((_state() if st is None else st).get(model) or {}).get("until") or 0)
    return t if t > now else 0.0


def alternates(tier: str | None = None) -> list[tuple[int, str]]:
    """(place from 1, model id) of each listed alternate that serves a run of `tier`, in list order: one with
    "tiers" serves only those, so never a run of unknown tier (a watcher call); an empty list, as in a route
    rule, serves every tier. One with another key or tiers not a list of names is ignored: a typo lifts no limit."""
    from . import project
    v = project.account_value(ALT_KEY)
    ok = [e for e in map(_entry, v if isinstance(v, list) else []) if e]
    return [(n, m) for n, (m, tiers) in enumerate(ok, 1) if not tiers or tier in tiers]


def _entry(e) -> tuple[str, list[str]] | None:
    """(model, tiers) of one listed alternate, or None for a malformed one."""
    m, tiers = (e, []) if isinstance(e, str) else (e.get("model"), e.get("tiers", [])) \
        if isinstance(e, dict) and set(e) <= {"model", "tiers"} else (None, None)
    return (m, tiers) if isinstance(m, str) and m and isinstance(tiers, list) and all(isinstance(t, str) for t in tiers) \
        else None


def problems(v=None) -> list[str]:
    """What is wrong with the quota alternates list `v` (default: the account's; config_problems, and the check when it is
    set): a value that is not a list, an entry alternates() ignores, and a tier name no run has, which serves no run."""
    from . import project
    from .failover import TIERS
    v = project.account_value(ALT_KEY) if v is None else v
    if v is not None and not isinstance(v, list):
        return [f"account setting {ALT_KEY}: give a list of models; no alternate is used"]
    out = []
    for i, e in enumerate(v or []):
        got = _entry(e)
        if got is None:
            out.append(f"account setting {ALT_KEY}[{i}]: give a model name or an object with a model and only a tiers list of "
                       "names; entry ignored")
        elif bad := [t for t in got[1] if t not in TIERS]:
            out.append(f"account setting {ALT_KEY}[{i}].tiers: unknown tier {bad[0]!r}; it serves no run")
    return out


def check_setting(dotted: str, v) -> str:
    """Why `v` is no good for account key `dotted` (ALT_KEY), else ''."""
    return (problems(v)[:1] or [""])[0] if dotted == ALT_KEY and v not in ("", None) else ""


def eligible(task: dict, cls: str | None) -> bool:
    """Whether a run may take an alternate: never a coordinator, plan, question, review, conclusion or chat reply."""
    return cls != "coordinator" and str(task.get("kind") or "") not in glmquota.SHORT_KINDS \
        and not task.get("reply_chat") and not glmquota.CONCLUSION.search(str(task.get("spec") or ""))


def _flash_ok(m: dict) -> bool:
    c = m.get("calls") or {}
    return int(c.get("n") or 0) >= FLASH_MIN_CALLS and int(c.get("refused") or 0) < FLASH_MAX * int(c["n"])


def flash_ok(model: str, st: dict | None = None) -> bool:
    """False for a model whose id says flash until its own refusal rule passes (FLASH_MAX of at least
    FLASH_MIN_CALLS calls): a tier, route or alternate takes such a model only then."""
    return "flash" not in model.lower() or _flash_ok((_state() if st is None else st).get(model) or {})


def rolled_back_models(project: str) -> set[str]:
    """The alternates the wave gate rolled back in `project` (rollout key `<project>:<model>`)."""
    from . import rollout
    return {k[len(project) + 1:] for k in rollout.rolled_back(FLAG) if k.startswith(f"{project}:")}


def room(db, cfg: dict, state, model: str, now: float, st: dict | None = None, project: str = "",
         tier: str | None = None) -> tuple[int, str] | None:
    """(place from 1, model) of the first listed alternate other than `model` that is served, not down, not
    rolled back in `project`, has room and serves `tier` (a tier-limited one needs a known tier), else None."""
    from . import modelrank
    st = _state() if st is None else st
    ids, off = modelrank.served(state, now) or [], rolled_back_models(project) if project else set()
    for n, m in alternates(tier):
        if m != model and m in ids and m not in off and not until(m, now, st) and not modelrank.down(db, cfg, state, m, now) \
                and flash_ok(m, st):
            return n, m
    return None


def route(db, cfg: dict, state, model: str, task: dict, cls: str | None, now: float, fmt=None,
          project: str = "", tier: str | None = None) -> dict | None:
    """None while `model`'s bucket has room; else the route entry's KEY record: {"from", "until", "why"} plus
    "to" and "n" (its place in the list, from 1) when an alternate has room. `fmt` shows a time."""
    st = _state()
    t = until(model, now, st)
    if not t:
        return None
    fmt = fmt or (lambda x: time.strftime("%H:%M UTC", time.gmtime(x)))
    rec = {"from": model, "until": t, "why": f"{model} quota bucket empty until {fmt(t)}"}
    if eligible(task, cls) and (got := room(db, cfg, state, model, now, st, project, tier)):
        n, m = got
        return {**rec, "to": m, "n": n, "why": f"{rec['why']}: alternate {n}, {m}"}
    return {**rec, "why": f"{rec['why']}: no alternate for its tier has room, fallback to the core provider"}
