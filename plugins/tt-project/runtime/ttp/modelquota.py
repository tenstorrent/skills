"""Per-model quota buckets on the chat endpoint (admission and the cut hold always; the alternates are release flag `glm_quota_alt`, rollout.py, off by default).

A quota 429 (chatbridge.quota_until) on a model, or an answer whose per-model rate-limit or quota header says
none remain, marks that model's bucket empty until its reset, in one account-wide file (~/.tt-project/quota/_models.json,
under a lock) every project on the host reads; an entry past its reset is ignored. The 429 body names a resource
and a window, not a model: the bucket is the model the request asked for.

No run is dispatched to a model whose bucket is empty, flag or not. With the flag on, a routed run on the chat provider
takes the first model of the account setting providers.chat.quota_alternates (an ordered list, empty by default;
an entry is a model id, or {"model": id, "tiers": ["light"]} for one that serves only those tiers of run: a malformed
entry is ignored)
that the endpoint serves, is not down (modelrank.down) and whose own bucket has room; with none it starts on the
core provider as before (fallback `quota`). Coordinator, plan, question, review, conclusion and person-facing
(`reply_chat`) runs never take an alternate this way (a planned check's own model is daemon._check_model's). A model
whose id contains `flash` is taken only once its server refusals (429/503 given up, rate-limit faults: count()) are
under FLASH_MAX of at least FLASH_MIN_CALLS calls.

The x-quota-remaining-llm_* headers give the lowest amount left across the endpoint's hourly, daily and monthly
windows, with no reset: an empty one marks the bucket to the end of the hour. When a longer window ran out, the
next run there takes one 429, whose reset then marks the real end (accepted: one refused call an hour at most).

Admission: each answer's reading is kept (`remaining`, `read_at`). A run starts on a model only when that reading,
less the expected size of every project's runs already in flight there (the register quota/_running.json, written at a run's start and removed at its end, an entry ignored after RUNNING_S), covers the run's own expected size
(expected(): the p75 of tokens, cached included, of the project's finished runs of its kind and tier on the model,
DEFAULT_NEED with fewer than MIN_RUNS). One that does not fit is routed like an empty bucket (alternate, then the
bounded wait, then the core provider) until the hour's end, or when the reading is from an earlier hour, when one run may probe and read it again;
a model never read is not held. A 429's reset can be seconds away, and the bucket then reopens nearly empty: a cut
(`cut`) holds it at least BACKOFF_S, doubling per cut in a row up to BACKOFF_MAX_S, until an answer shows tokens
left; a 429 naming a window of MINUTE_S or less (the per-minute cap) holds the model only until that
window's reset (`minute_until`, never past MINUTE_S): until() reports it, so the next start takes an alternate
with room or waits the minute, and the hourly bucket (`until`, `empty`, `streak`) stays as it was.

Each mark also keeps the bucket's empty windows (`empty`: [start, end] pairs, kept EMPTY_S): empty_minutes()
gives the minutes per UTC hour each model's bucket was empty, for the daily GLM-share lines (glmshare.report).
The glm_quota_alt wave judge (glmshare.judge_quota) judges each alternate's tasks in a project against its own
Claude baseline; a worse one is rolled back for that project alone (rollout key `<project>:<model>`, read by
rolled_back_models()), so room() skips it there until `ttp rollout arm glm_quota_alt <project>:<model>`."""

from __future__ import annotations

from collections.abc import Iterator
import re
import time

from . import glmquota

FLAG = "glm_quota_alt"
KEY = "quota_alt"              # the route entry's {"from", "until", "why", "to"?, "n"?}
FILE = "_models"               # glmquota's file key: quota/_models.json
TALLY = "_tally"               # quota/_tally.json: today's chat run counts per project
RUNNING = "_running"           # quota/_running.json: {"<project>:<run>": {model, need, at}} for every project's GLM runs
READ_KEEP_S = 30               # an unchanged reading is rewritten at most this often
RUNNING_S = 2 * 3600           # a register entry this old is a run whose end was never recorded: ignored
ALT_KEY = "providers.chat.quota_alternates"   # account setting: the ordered alternates list
FLASH_MAX, FLASH_MIN_CALLS = 0.05, 20
COUNT_S = 7 * 86400            # a model's call and refusal counts start over this often
EMPTY_S = 8 * 86400            # a model's empty windows are kept this long (past the 7-day report)
DAY_S = 86400                  # the window of the empty-bucket report and alert
HOUR_S = 3600
ALERT_H = 4                    # hours empty of the last day that raise the alert (coordinator.quota_empty_alert_h)
NAMED_WINDOW = 4               # fields of an empty-window record whose limit a 429 named: start, end, resource, window_s
                               # (a 5th, the 429's own reset, when it gave one still ahead; else the end stands for it)
MINUTE_S = 60                  # a 429 naming a window this short is the per-minute cap: a short hold, never a bucket mark
BACKOFF_S, BACKOFF_MAX_S = 120, 1800   # a cut holds the model at least this long, doubling per cut in a row
DEFAULT_NEED, MIN_RUNS, HISTORY = 2_000_000, 3, 200   # expected tokens with no history; runs needed, runs read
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


def mark(model: str, got: dict | None = None, now: float | None = None, cut: bool = False) -> None:
    """`model`'s bucket is empty until got['reset'] (else the end of this UTC hour; a later mark already there
    stays), with the 429's used/limit. `cut`: a run's 429 (its reset may be seconds away): held at least the backoff."""
    got = got or {}
    if not model:
        return
    now = time.time() if now is None else now
    reset = float(got.get("reset") or 0)
    if float(got.get("window_s") or 3600) <= MINUTE_S:   # the per-minute cap says nothing of the hourly bucket
        if got.get("reset") and reset <= now:
            return   # that minute has already reset
        with glmquota._locked(FILE) as path:
            st = glmquota._read(path)
            st[model] = {**(st.get(model) or {}), "minute_until": min(reset, now + MINUTE_S) if reset > now else now + MINUTE_S}
            glmquota._write(path, st)
        return
    with glmquota._locked(FILE) as path:
        st = glmquota._read(path)
        m = st.get(model) or {}
        prev = float(m.get("until") or 0)
        streak = int(m.get("streak") or 0) if now - prev < BACKOFF_MAX_S else 0
        end = max(reset if reset > now else _hour_end(now), prev)
        if cut and reset > now:
            end = max(end, now + min(BACKOFF_S << streak, BACKOFF_MAX_S))
        empty = [w for w in m.get("empty") or [] if w[1] > now - EMPTY_S]
        # what ran out (the 429's resource, window and own reset, which may be earlier than the hold's end): kept
        # with the window, so status can name the limit and when it resets
        tag = [str(got["resource"]), int(got["window_s"]), reset if reset > now else 0] if got.get("resource") and got.get("window_s") else []
        if empty and empty[-1][1] >= now:
            empty[-1][1:] = [end, *(tag or empty[-1][2:])]   # still empty: the window grows
        else:
            empty.append([now, end, *tag])
        st[model] = {**m, "until": end, "at": now, "empty": empty,
                     # a start the cut hold let through, cut again (the bridge's own mark may already stand ahead of it)
                     **({"streak": streak + (now >= float(m.get("cut_end") or 0)), "cut_end": end} if cut else {}),
                     **{k: int(got[k]) for k in ("used", "limit") if isinstance(got.get(k), (int, float))}}
        glmquota._write(path, st)


def empty_minutes(since: float, now: float, st: dict | None = None) -> dict[str, dict[float, float]]:
    """{model: {UTC hour start: minutes its bucket was empty}} over [since, now), from the marked windows."""
    out: dict[str, dict[float, float]] = {}
    for model, m in (_state() if st is None else st).items():
        for w in (m.get("empty") or []) if isinstance(m, dict) else []:
            a, b = max(float(w[0]), since), min(float(w[1]), now)
            while a < b:
                e, hs = _hour_end(a), out.setdefault(model, {})
                hs[e - 3600] = round(hs.get(e - 3600, 0) + (min(b, e) - a) / 60, 1)
                a = e
    return out


def empty_why(since: float, now: float, st: dict | None = None) -> dict[str, tuple]:
    """{model: (resource, window_s, start, end, reset)} of its latest empty window in [since, now), start and end
    (the hold's) unclipped, reset the 429's own (the end when it gave none); a model whose latest window the 429
    did not name (a header mark) is left out."""
    out: dict[str, tuple] = {}
    for model, m in (_state() if st is None else st).items():
        wins = [w for w in (m.get("empty") or []) if float(w[1]) > since and float(w[0]) < now] if isinstance(m, dict) else []
        if wins and len(w := max(wins, key=lambda w: w[0])) >= NAMED_WINDOW:   # the latest window, named or not
            out[model] = (str(w[2]), int(w[3]), float(w[0]), float(w[1]), float(w[4] if len(w) > 4 and w[4] else w[1]))
    return out


def empty_now_lines(now: float, fmt) -> list[str]:
    """The status lines of buckets empty now whose limit the 429 named: the limit, since when and its reset
    (`fmt` writes a time)."""
    return [f"quota bucket of {m} empty: {limit_name(r, w)} reached {fmt(a)}, resets {fmt(t)}"
            for m, (r, w, a, b, t) in sorted(empty_why(now - DAY_S, now).items()) if b > now]


def claim_daily_alert(model: str, now: float) -> bool:
    """True once per DAY_S per model, host-wide: the first caller stamps the shared record, so projects sharing it
    raise one alert between them."""
    with glmquota._locked(FILE) as path:
        st = glmquota._read(path)
        m = st.get(model) or {}
        if now - float(m.get("alerted") or 0) < DAY_S:
            return False
        st[model] = {**m, "alerted": now}
        glmquota._write(path, st)
    return True


def limit_name(resource: str, window_s: int) -> str:
    """'hourly request limit', 'daily token limit', ... for a 429's resource and window."""
    win = {MINUTE_S: "per-minute", HOUR_S: "hourly", DAY_S: "daily"}.get(window_s, f"{window_s} s")
    return f"{win} {resource.removeprefix('llm_').rstrip('s')} limit"


def note(model: str, headers, now: float | None = None) -> None:
    """An answer's per-model rate-limit headers (x-ratelimit-remaining-* or the endpoint's x-quota-remaining-llm_*):
    none left marks `model`'s bucket empty until their reset; any reading is kept for admission."""
    if headers is None or not model:
        return
    h = {str(k).lower(): str(v).strip() for k, v in headers.items()}
    resets = [_reset(h, time.time() if now is None else now, kind) for kind in ("tokens", "requests")
              if any(re.fullmatch(r"-?\d+", v) and int(v) <= 0 for v in
                     (h.get(f"x-ratelimit-remaining-{kind}", ""), h.get(f"x-quota-remaining-llm_{kind}", "")))]
    if resets:
        mark(model, {"reset": max(resets)}, now)
    left = [int(v) for v in (h.get("x-ratelimit-remaining-tokens", ""), h.get("x-quota-remaining-llm_tokens", ""))
            if re.fullmatch(r"-?\d+", v)]
    if left:
        with glmquota._locked(FILE) as path:
            st = glmquota._read(path)
            m, at = st.get(model) or {}, time.time() if now is None else now
            if m.get("remaining") == min(left) and at - float(m.get("read_at") or 0) < READ_KEEP_S:
                return   # the same reading again: no rewrite
            st[model] = {**m, "remaining": min(left), "read_at": at,
                         **({"streak": 0} if min(left) > 0 else {})}   # tokens left: the backoff starts over
            glmquota._write(path, st)


def count(model: str, calls: int, refusals: int, now: float | None = None, hung: int = 0) -> None:
    """Add a finished chat run's calls, server refusals and hung calls (timed out with no byte, then retried)
    to `model`'s counts (the flash rule reads the first two)."""
    if not model or (calls <= 0 and hung <= 0):   # a run whose every call hung is counted too
        return
    now = time.time() if now is None else now
    with glmquota._locked(FILE) as path:
        st = glmquota._read(path)
        m = st.get(model) or {}
        c = m.get("calls") if now - float((m.get("calls") or {}).get("since") or 0) < COUNT_S else None
        c = c or {"since": now, "n": 0, "refused": 0}
        st[model] = {**m, "calls": {**c, "n": c["n"] + calls, "refused": c["refused"] + refusals,
                                    **({"hung": c.get("hung", 0) + hung} if hung else {})}}
        glmquota._write(path, st)


def tally(project: str, what: str, now: float | None = None, n: int = 1, model: str = "") -> None:
    """Count one of `project`'s runs of `model` today (UTC), one an alternate served excepted: started, ok, limit
    (ended by the quota) or held (kept off its model by admission), account-wide in quota/_tally.json."""
    if model in {m for _, m in alternates()}:
        return
    day = time.strftime("%Y-%m-%d", time.gmtime(time.time() if now is None else now))
    try:
        with glmquota._locked(TALLY) as path:
            st = glmquota._read(path)
            st = st if st.get("day") == day else {"day": day}
            st[project] = {**st.get(project, {}), what: max(0, st.get(project, {}).get(what, 0) + n)}
            glmquota._write(path, st)
    except OSError:   # a count only: the run goes on
        pass


def tally_line(project: str, now: float | None = None) -> str:
    """The status line of `project`'s counts today, else ''."""
    st = glmquota._read(glmquota._file(TALLY))
    c = st.get(project) if st.get("day") == time.strftime("%Y-%m-%d", time.gmtime(time.time() if now is None else now)) else None
    return "GLM runs today: " + ", ".join(f"{(c or {}).get(k, 0)} {t}" for k, t in (
        ("started", "started"), ("ok", "ok"), ("limit", "ended limit"), ("held", "held by admission"))) if c else ""


def _state() -> dict:
    return glmquota._read(glmquota._file(FILE))


def until(model: str, now: float | None = None, st: dict | None = None) -> float:
    """When `model`'s bucket refills (or its per-minute hold ends), or 0 when it has room."""
    now = time.time() if now is None else now
    m = (_state() if st is None else st).get(model) or {}
    t = max(float(m.get("until") or 0), float(m.get("minute_until") or 0))
    return t if t > now else 0.0


def expected(db, model: str, kind: str, tier: str) -> int:
    """The p75 of tokens (input, cached and output) of this project's last finished runs of `kind` and `tier` on
    `model`; DEFAULT_NEED with fewer than MIN_RUNS."""
    n = sorted(r["n"] for r in db.q(
        "SELECT COALESCE(r.input_tokens,0)+COALESCE(r.cache_read_tokens,0)+COALESCE(r.output_tokens,0) AS n FROM runs r "
        "JOIN tasks t ON t.id=r.task WHERE r.model=? AND r.status='ok' AND t.kind=? AND t.tier=? "
        "ORDER BY r.id DESC LIMIT ?", (model, kind, tier, HISTORY)))
    return n[min(len(n) - 1, len(n) * 3 // 4)] if len(n) >= MIN_RUNS else DEFAULT_NEED


def _live(st: dict, now: float) -> dict:
    out = {}
    for k, v in st.items():
        try:
            if now - float(v["at"]) < RUNNING_S and int(v["need"]) >= 0 and v["model"]:
                out[k] = v
        except (KeyError, TypeError, ValueError):
            pass   # an unreadable entry counts for nothing
    return out


def begin(db, project: str, run_id: int, model: str, kind: str, tier: str, now: float | None = None) -> None:
    """Register a GLM run of `project` as in flight on `model` with its expected size (read by inflight)."""
    now = time.time() if now is None else now
    try:
        with glmquota._locked(RUNNING) as path:
            st = _live(glmquota._read(path), now)
            st[f"{project}:{run_id}"] = {"model": model, "need": expected(db, model, kind, tier), "at": now}
            glmquota._write(path, st)
    except OSError:   # a count only: the run goes on
        pass


def finish(project: str, run_id: int) -> None:
    """Take the run off the in-flight register."""
    try:
        with glmquota._locked(RUNNING) as path:
            st = glmquota._read(path)
            if st.pop(f"{project}:{run_id}", None) is not None:
                glmquota._write(path, st)
    except OSError:
        pass


def inflight(model: str, now: float | None = None) -> int:
    """The expected tokens of every project's registered runs now running on `model`."""
    st = _live(glmquota._read(glmquota._file(RUNNING)), time.time() if now is None else now)
    return sum(int(v["need"]) for v in st.values() if v["model"] == model)


def fit_until(db, model: str, kind: str, tier: str, now: float, st: dict | None = None) -> float:
    """0 when a run of `kind` and `tier` may start on `model`: no reading yet, or the reading less the runs in
    flight covers its expected size, or the reading is from an earlier hour with none in flight (one run may
    probe). Else when to look again: the hour's end, where the reading cannot rise before it."""
    m = (_state() if st is None else st).get(model) or {}
    if m.get("remaining") is None:
        return 0.0
    busy, end = inflight(model, now), _hour_end(now)
    stale = float(m.get("read_at") or 0) < end - 3600   # a reading from an earlier hour says nothing of this one's
    if stale and not busy:
        return 0.0
    if not stale and int(m["remaining"]) - busy >= expected(db, model, kind, tier):
        return 0.0
    return now + 60 if stale else end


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
        if isinstance(e, dict) and set(e) <= {"model", "tiers", "split"} and isinstance(e.get("split", False), bool) \
        else (None, None)
    return (m, tiers) if isinstance(m, str) and m and isinstance(tiers, list) and all(isinstance(t, str) for t in tiers) \
        else None


def split_models() -> set[str]:
    """The listed alternates marked {"split": true}: they take their share of eligible runs beside the primary
    while it has room (split_route), not only once it has none."""
    from . import project
    v = project.account_value(ALT_KEY)
    return {e["model"] for e in (v if isinstance(v, list) else []) if isinstance(e, dict) and e.get("split") is True and _entry(e)}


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
            out.append(f"account setting {ALT_KEY}[{i}]: give a model name or an object with a model, a tiers list of "
                       "names and a split true or false only; entry ignored")
        elif bad := [t for t in got[1] if t not in TIERS]:
            out.append(f"account setting {ALT_KEY}[{i}].tiers: unknown tier {bad[0]!r}; it serves no run")
    return out


def check_setting(dotted: str, v) -> str:
    """Why `v` is no good for account key `dotted` (ALT_KEY), else ''."""
    return (problems(v)[:1] or [""])[0] if dotted == ALT_KEY and v not in ("", None) else ""


def eligible(task: dict, cls: str | None) -> bool:
    """Whether a run may take an alternate: never a coordinator, plan, question, review, non-code conclusion or chat reply."""
    return cls != "coordinator" and str(task.get("kind") or "") not in glmquota.SHORT_KINDS \
        and not task.get("reply_chat") and not glmquota.conclusion_run(task)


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


def rooms(db, cfg: dict, state, model: str, now: float, st: dict | None = None, project: str = "",
          tier: str | None = None, kind: str = "") -> Iterator[tuple[int, str]]:
    """(place from 1, model) of each listed alternate other than `model` that is served, not down, not
    rolled back in `project`, has room (a run of `kind` fits its remaining tokens) and serves `tier` (a
    tier-limited one needs a known tier), in list order."""
    from . import modelrank
    st = _state() if st is None else st
    ids, off = modelrank.served(state, now) or [], rolled_back_models(project) if project else set()
    return ((n, m) for n, m in alternates(tier)
            if m != model and m in ids and m not in off and not until(m, now, st) and not modelrank.down(db, cfg, state, m, now)
            and flash_ok(m, st) and (not kind or not fit_until(db, m, kind, tier or "", now, st)))


def room(db, cfg: dict, state, model: str, now: float, st: dict | None = None, project: str = "",
         tier: str | None = None, kind: str = "") -> tuple[int, str] | None:
    """The first of rooms(), else None."""
    return next(iter(rooms(db, cfg, state, model, now, st, project, tier, kind)), None)


def free_room(model: str, now: float, st: dict, cfg: dict) -> float:
    """The share of `model`'s known limits still free: the lower of this minute's pace (glmquota.pace_free) and,
    from a reading taken this hour, the tokens left over its size. A limit not yet learned counts as all free."""
    q = glmquota.conf(cfg)
    minute = glmquota.pace_free(model, now, q.get("pace_per_minute", 0), q.get("pace_adaptive", True))
    m = st.get(model) or {}
    left, size = m.get("remaining"), m.get("limit")
    fresh = float(m.get("read_at") or 0) >= _hour_end(now) - HOUR_S
    # a 429's limit may count requests while the reading counts tokens: only a pair that can be one unit is a share
    hour = left / size if fresh and isinstance(left, (int, float)) and isinstance(size, (int, float)) and 0 < size and 0 <= left <= size else 1.0
    return min(minute, hour)


def split_route(db, cfg: dict, state, model: str, task: dict, cls: str | None, now: float, project: str = "",
                tier: str | None = None) -> dict | None:
    """The route entry's KEY record when `model`, which has room, shares this run with the alternates marked split:
    the one with room (rooms()) and the most free room (free_room) takes it when it has more than `model`; a tie
    stays on `model`, and an alternate tie goes to the first listed. None when it stays, none is marked or the run
    may take no alternate (eligible)."""
    marked = split_models()
    if not marked or not eligible(task, cls):
        return None
    st = _state()
    cands = [(n, m) for n, m in rooms(db, cfg, state, model, now, st, project, tier, str(task.get("kind") or "")) if m in marked]
    if not cands:
        return None
    n, m = max(cands, key=lambda c: free_room(c[1], now, st, cfg))
    if free_room(m, now, st, cfg) <= free_room(model, now, st, cfg):
        return None
    return {"from": model, "until": 0.0, "to": m, "n": n, "why": f"{model} and {m} share eligible runs: {m} has more free room"}


def route(db, cfg: dict, state, model: str, task: dict, cls: str | None, now: float, fmt=None,
          project: str = "", tier: str | None = None, alternate: bool = True) -> dict | None:
    """None while `model`'s bucket has room and the run fits its remaining tokens; else the route entry's KEY record:
    {"from", "until", "why"} (and "minute" while only the per-minute cap holds it) plus "to" and "n" (its place in the list, from 1) when an alternate has room and
    `alternate` (the glm_quota_alt flag) lets the run take one. `fmt` shows a time."""
    st, kind = _state(), str(task.get("kind") or "")
    t, fit = until(model, now, st), 0.0
    minute = bool(t) and float((st.get(model) or {}).get("until") or 0) <= now   # only the per-minute cap holds it
    if not t or minute:
        fit = fit_until(db, model, kind, tier or "", now, st)
    if not t and not fit:
        return None
    if minute and fit:   # a run that does not fit waits for the hour, not the minute
        t, minute = 0.0, False
    fmt = fmt or (lambda x: time.strftime("%H:%M UTC", time.gmtime(x)))
    rec = {"from": model, "until": t or fit, "why": (f"{model} per-minute cap reached until {fmt(t)}" if minute else
           f"{model} quota bucket empty until {fmt(t)}") if t else
           f"{model} remaining tokens do not cover this {kind} run until {fmt(fit)}", **({"minute": True} if minute else {})}
    ok = alternate and eligible(task, cls)
    if ok and (got := room(db, cfg, state, model, now, st, project, tier, kind)):
        n, m = got
        return {**rec, "to": m, "n": n, "why": f"{rec['why']}: alternate {n}, {m}"}
    return {**rec, "why": f"{rec['why']}: " + ("no alternate for its tier has room" if ok else
                                                "this run takes no alternate") + ", fallback to the core provider"}


def paced_route(db, cfg: dict, state, model: str, task: dict, cls: str | None, now: float, project: str = "",
                tier: str | None = None) -> dict | None:
    """The route entry's KEY record for a run `model`'s host pace (glmquota.paced) sheds: the first alternate with room
    (as route() picks one), recorded with `cause` the pace's reason; None when the run may not take one or none has room."""
    if not eligible(task, cls) or not (got := room(db, cfg, state, model, now, None, project, tier, str(task.get("kind") or ""))):
        return None
    n, m = got
    return {"from": model, "until": 0.0, "cause": glmquota.REASON, "to": m, "n": n,
            "why": f"{model} is held to its host pace: alternate {n}, {m}"}
