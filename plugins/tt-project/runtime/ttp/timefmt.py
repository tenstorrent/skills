# SPDX-FileCopyrightText: © 2026 Tenstorrent USA, Inc.
# SPDX-License-Identifier: Apache-2.0
"""A project's home time zone, and times shown to the user in it.

Projects often run on a box set to UTC while the user works from a workstation in another zone. Each
project keeps the IANA zone of the user's workstation as `home_timezone` in its project.json, with the
machine that last set it as `home_timezone_from`:

- `ttp new` records the zone of the machine it runs on; created on another machine from a
  workstation, it records the workstation's zone (sent as `--home-tz`), never the box's. From an ssh
  login (a server's zone) it sends none, and the project gets the `migrate` zone with no
  `home_timezone_from`, so no machine's spend push moves it before the workstation's next connect.
- `ttp connect` from a workstation sends its current zone (`--home-tz`), and so does a local
  `ttp connect` typed on the project's own machine; neither does from an ssh login (a server's zone). A machine's spend push
  (globalcap.push) carries its zone too, and moves only the projects that machine set last. A
  change is logged once in the feed (old -> new), so the zone follows a travelling user.
- A project without one (made before this existed) gets, once, the account's `budget.timezone` if
  set, else this machine's zone (`migrate`, at daemon start). Its workstation's next connect corrects it.

- A zone the user sets (`ttp config`, or a coordinator's config_set carrying their words) stays:
  `home_timezone_from` becomes `user`, and connects and spend pushes leave it, logging once in the
  feed each other zone a workstation reports. `ttp config <project> home_timezone follow` hands it
  back to the workstation, whose next connect sets it.

`budget.timezone` defaults to the home zone; an explicit setting (account or project) wins.
"""
from __future__ import annotations

import os
import re
import subprocess
import time
from datetime import datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

KEY = "home_timezone"
FROM_KEY = "home_timezone_from"
USER = "user"          # home_timezone_from of a zone the user set: kept until they change it
FOLLOW = "follow"      # `ttp config <project> home_timezone follow`: follow the workstation again
KEPT_KEY = "home_timezone_kept"   # kv: the last workstation zone logged as not followed
LOCALTIME = Path("/etc/localtime")
ETC_TIMEZONE = Path("/etc/timezone")


def valid(name) -> str | None:
    """`name` as an IANA zone name ('America/Los_Angeles'), or None when it is not one. A path into
    a zoneinfo folder (TZ=':/usr/share/zoneinfo/Europe/Paris', a /etc/localtime target) gives its name."""
    if not isinstance(name, str):
        return None
    name = name.strip().lstrip(":")
    if "zoneinfo/" in name:
        name = name.rsplit("zoneinfo/", 1)[1]
        for pre in ("posix/", "right/"):
            name = name.removeprefix(pre)
    if not name or name.startswith("/") or ".." in name or len(name) > 64:
        return None
    try:
        ZoneInfo(name)
    except (ZoneInfoNotFoundError, ValueError, OSError):
        return None
    return name


def detect_local(env: dict | None = None, localtime: Path | None = None, etc_timezone: Path | None = None,
                 timedatectl: bool = True) -> str:
    """This machine's IANA zone: TZ when it names one, else the /etc/localtime link's target (macOS and
    Linux), else /etc/timezone or timedatectl; UTC when none of them says."""
    env = os.environ if env is None else env
    forced = valid(env.get("TTP_TEST_LOCAL_TZ"))   # tests: never the zone of the machine running them
    if forced:
        return forced
    tz = valid(env.get("TZ"))
    if tz:
        return tz
    try:
        tz = valid(os.readlink(localtime or LOCALTIME))
        if tz:
            return tz
    except OSError:
        pass
    try:
        tz = valid((etc_timezone or ETC_TIMEZONE).read_text().splitlines()[0])
        if tz:
            return tz
    except (OSError, IndexError, UnicodeDecodeError):
        pass
    if timedatectl:
        try:
            r = subprocess.run(["timedatectl", "show", "-p", "Timezone", "--value"], capture_output=True,
                               text=True, timeout=3)
            tz = valid(r.stdout) if r.returncode == 0 else None
            if tz:
                return tz
        except (OSError, subprocess.SubprocessError):
            pass
    return "UTC"


def in_ssh_login(env: dict | None = None) -> bool:
    """This process runs under an ssh login: the machine's own zone is a server's, not the user's."""
    env = os.environ if env is None else env
    return bool(env.get("SSH_CONNECTION") or env.get("SSH_TTY") or env.get("SSH_CLIENT"))


# the zone -----------------------------------------------------------------------------------------
def zone_name(cfg: dict | None) -> str:
    """The home zone of a project's settings (raw or layered project.json); UTC when it has none."""
    return valid((cfg or {}).get(KEY)) or "UTC"


def home(p) -> str:
    """A Project's home zone name; UTC when it has none."""
    return zone_name(p.raw_config())


def zone(p_or_cfg) -> ZoneInfo:
    """The home zone of a Project or its settings, as a tzinfo."""
    cfg = p_or_cfg if isinstance(p_or_cfg, dict) else p_or_cfg.raw_config()
    return ZoneInfo(zone_name(cfg))


def _tz(where) -> ZoneInfo:
    if where is None:
        return ZoneInfo("UTC")
    if isinstance(where, ZoneInfo):
        return where
    if isinstance(where, str):
        return ZoneInfo(valid(where) or "UTC")
    return zone(where)


def tzinfo(where) -> ZoneInfo:
    """The zone of `where` (a zone name, ZoneInfo, Project or settings; None is UTC), as a tzinfo."""
    return _tz(where)


# formatting ---------------------------------------------------------------------------------------
def dur(s: float) -> str:
    """A span as '2h13m', '45m' or '30s'."""
    s = int(s)
    return f"{s // 3600}h{s % 3600 // 60:02d}m" if s >= 3600 else f"{s // 60}m" if s >= 60 else f"{s}s"


def long(ts: float, where) -> str:
    """'2026-10-09 23:32 UTC': `ts` in the zone of `where` (a zone name, ZoneInfo, Project or settings)."""
    return datetime.fromtimestamp(ts, _tz(where)).strftime("%Y-%m-%d %H:%M %Z")


def long_utc(ts: float, where) -> str:
    """'2026-10-27 18:45 PDT (2026-10-28 01:45 UTC)': long() with the UTC moment, once when the zone is UTC."""
    here, utc = long(ts, where), long(ts, None)
    return here if here == utc else f"{here} ({utc})"


def today(ts: float, where) -> str:
    """'2026-10-27': the date at `ts` in the zone of `where`, which may differ from the UTC date."""
    return datetime.fromtimestamp(ts, _tz(where)).strftime("%Y-%m-%d")


def short(ts: float, where, now: float | None = None) -> str:
    """'23:32 UTC' within 20 hours of now, 'Fri 23:32 UTC' within 6 days, else the date ('2026-12-03 23:32 UTC'):
    a weekday-only time a week or more away reads as the nearer day of that name."""
    gap = abs(ts - (now if now is not None else time.time()))
    if gap >= 6 * 86400:
        return long(ts, where)
    fmt = "%H:%M %Z" if gap < 20 * 3600 else "%a %H:%M %Z"
    return datetime.fromtimestamp(ts, _tz(where)).strftime(fmt)


STAMP_AHEAD_S = 60      # a leading stamp later than the send time by more than this was estimated
STAMP_BEHIND_S = 900    # and one earlier by more than this is stale


def send_stamped(text: str, where, now: float | None = None) -> tuple[str, str]:
    """(`text`, '') or, when it opens with an 'HH:MM <home zone abbreviation>' stamp more than a minute
    ahead of the send time `now` or more than 15 minutes behind it, (`text` with that stamp set to the send
    time, a line saying so): a model writes its message's own time from an estimate. Only a stamp at the very
    start counts (one quoted or later in the text is left), in the zone's abbreviation at `now`; the stamp is
    read as the nearest such clock time, so one across midnight is a minute off, not a day."""
    at = datetime.fromtimestamp(time.time() if now is None else now, _tz(where))
    m = re.match(rf"\s*(?P<h>\d{{1,2}}):(?P<m>\d{{2}})\s+{re.escape(abbrev(where, at.timestamp()))}(?![\w+-])", text)
    base = at.replace(second=0, microsecond=0)
    try:
        stamp = base.replace(hour=int(m["h"]), minute=int(m["m"])) if m else None
    except ValueError:   # not a clock time, such as 25:10
        stamp = None
    if stamp is None:
        return text, ""
    off = min(((stamp + timedelta(days=d) - base).total_seconds() for d in (-1, 0, 1)), key=abs)
    if -STAMP_BEHIND_S <= off <= STAMP_AHEAD_S:
        return text, ""
    new = base.strftime("%H:%M")
    return (text[:m.start("h")] + new + text[m.end("m"):],
            f"its leading stamp {m['h']}:{m['m']} was {dur(abs(off))} {'ahead of' if off > 0 else 'behind'} the send "
            f"time; sent as {new}")


def clock(env: dict | None = None, now: float | None = None) -> str:
    """'23:32:05 UTC': now in the home zone of the project in `env` or this process's environment
    (TTP_PROJECT), for lines people read live (a run's notes); UTC without one."""
    where = None
    try:
        base = (env or {}).get("TTP_PROJECT") or os.environ.get("TTP_PROJECT")
        if base:
            from .project import Project
            where = zone(Project(base))
    except Exception:
        where = None
    return datetime.fromtimestamp(time.time() if now is None else now, _tz(where)).strftime("%H:%M:%S %Z")


def ambient() -> str:
    """The zone for a time shown without a project in hand: the home zone of the project in
    TTP_PROJECT, else the account's budget.timezone, else this machine's."""
    try:
        base = os.environ.get("TTP_PROJECT")
        if base:
            from .project import Project
            tz = valid(Project(base).raw_config().get(KEY))
            if tz:
                return tz
        return fallback()[0]
    except Exception:
        return "UTC"


def reading_zone(where=None) -> ZoneInfo:
    """The zone a zone-less time the user typed (`--expires 2026-10-26T15:30`) is read in: the home zone of
    `where` (a zone name, ZoneInfo, Project or settings) when it has one, else ambient() (the home zone of
    the project in TTP_PROJECT, else the account's budget.timezone, else this machine's), never UTC by
    default."""
    if isinstance(where, ZoneInfo):
        return where
    name = None
    try:
        name = valid(where) if isinstance(where, str) else valid(where.get(KEY)) if isinstance(where, dict) \
            else valid(where.raw_config().get(KEY)) if where is not None else None
    except Exception:
        name = None
    return ZoneInfo(name or ambient())


def abbrev(where, ts: float | None = None) -> str:
    """The zone's abbreviation at `ts` (now by default): 'UTC', or the zone's own ('<zone>')."""
    return datetime.fromtimestamp(ts if ts is not None else time.time(), _tz(where)).strftime("%Z")


# recording ----------------------------------------------------------------------------------------
def set_home(p, tz: str | None, source: str = "", why: str = "") -> bool:
    """Make `tz` the project's home zone, set from machine `source`. Logs one feed line when the zone
    changes (old -> new); returns whether it did. An invalid zone changes nothing."""
    tz = valid(tz)
    if not tz:
        return False
    raw = p.raw_config()
    if p.config_status != "ok" or not raw:
        return False                      # never write a project.json read from a fallback copy
    old = valid(raw.get(KEY))
    changed = old != tz
    if raw.get(FROM_KEY) == USER:
        # A zone the user chose stays; each new zone a workstation reports is logged once.
        if old and changed and p.db.kv(KEPT_KEY) != tz:
            p.db.set_kv(KEPT_KEY, tz)
            p.db.post("out", f"Home time zone kept {old} (set by the user), "
                      f"{f'workstation {source}' if source else 'a workstation'} reports {tz}.",
                      chat=None, kind="info", severity="low")
        return False
    # The harness follows a machine's clock here (`ttp connect`, a spend push), never a typed choice.
    setter = {"by": "harness", "via": f"home zone ({why})"[:80] if why else "home zone"}
    from .configwho import Protected
    try:
        if changed:
            p.set_config(KEY, tz, by=setter)
        if source and raw.get(FROM_KEY) != source:
            p.set_config(FROM_KEY, source, by=setter)
    except Protected:   # a zone the user or a coordinator set stays (refused and raised to the coordinator)
        return False
    if changed and old:
        p.db.post("out", f"Home time zone {old} -> {tz}" + (f" ({why})" if why else "") + ".",
                  chat=None, kind="info", severity="low")
    return changed


def follow_push(p, tz: str | None, source: str) -> bool:
    """A machine's spend push carried its zone: follow it only when that machine set the zone last
    (another machine pushing, such as a server, never moves it)."""
    raw = p.raw_config()
    if not source or raw.get(FROM_KEY) != source:
        return False
    return set_home(p, tz, source, f"from {source}")


def mark_user_set(p, by) -> None:
    """After `home_timezone` was set (Project.set_config): a zone the user set (`ttp config` at a terminal,
    or a coordinator's config_set carrying their words), or a coordinator set with `ttp config`, is marked
    `home_timezone_from` = USER, so no connect or spend push moves it."""
    from . import configwho
    who = configwho.role(by)
    if (who == "user" or who == "coordinator" and (by or {}).get("via") == "cli") \
            and p.raw_config().get(FROM_KEY) != USER:
        p.set_config(FROM_KEY, USER, by=by)
        if p.established():   # each workstation zone is logged afresh against this choice
            p.db.set_kv(KEPT_KEY, "")


def hand_back(p, by) -> None:
    """`ttp config <project> home_timezone follow`: the zone follows the workstation again. It keeps its
    value, loses its USER mark and goes back to the harness, so the next connect sets both again. A
    coordinator never does this to a zone the user set."""
    from . import configwho
    who = configwho.role(by)
    if who not in configwho.OWNERS or who == "coordinator" and p.established() \
            and configwho.role(configwho.lookup(p.db, KEY, p.raw_config())) == "user":
        raise configwho.Protected(f"{KEY} {FOLLOW}: only the user hands a zone they set back to the workstation")
    p.unset_config(FROM_KEY, by=by)
    if p.established():
        back, after = configwho.by("harness", via=f"home zone ({FOLLOW})"), p.raw_config()
        for k in (KEY, FROM_KEY):
            configwho.record(p.db, k, back, after=after)


def fallback() -> tuple[str, bool]:
    """The zone for a project no workstation sent one for: the account's budget.timezone if set,
    else this machine's. Returns (zone, whether it is the account's)."""
    from .project import load_account_settings
    acct = valid((load_account_settings().get("budget") or {}).get("timezone"))
    return acct or detect_local(), bool(acct)


def migrate(p, log=None) -> str | None:
    """A project with no home zone gets the account's budget.timezone if set, else this machine's
    zone. Returns the zone it set, or None when it had one."""
    raw = p.raw_config()
    if p.config_status != "ok" or not raw or valid(raw.get(KEY)):
        return None
    tz, acct = fallback()
    p.set_config(KEY, tz, by={"by": "default", "via": "home zone"})
    if log:
        log(f"home time zone set to {tz} ({'the account budget.timezone' if acct else 'this machine'}); "
            f"the workstation's next ttp connect corrects it")
    return tz
