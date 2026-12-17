# SPDX-FileCopyrightText: © 2026 Tenstorrent USA, Inc.
# SPDX-License-Identifier: Apache-2.0
"""Loaded-settings readback: a change that works only when certain settings are active is verified only
when the project that runs it has loaded them. Model-free, read only: it reports, it never sets a key.

A hook, guard or check that a settings key switches on (worker.handoff_checks, ask_gate.refuse: empty by
default, so the committed code is inert) is declared by its change as `needs_settings` in the hand-off
(result.json): a list of `key` (set to anything but its default, `[]` and `""` included) or `key=<json
value>` (equal to it). `readback` compares each with what the project loads, read the way the daemon reads
it (project.settings_at: the defaults, the account settings and project.json layered). Per key:
  match     the loaded value is what the change needs;
  inert     the key is empty or still its default: the committed code does nothing there;
  mismatch  a value was needed and the loaded one differs.
Anything but a match is "not verified": a passing check in a worktree is not a live one (`unverified`).
`INERT_WHEN_EMPTY` lists the keys whose empty default switches a guard off; a readback of every project
names those still empty (`settings.inert`), informational unless a change needs them. The settings are read
as the daemon reads them (`project.settings_at`, which writes nothing; `claimcheck.handoff_mark` passes its
own project's `config()`). A mistyped key reads back as inert, never as a match.
Callers: `ttp deployed --needs` (each project's readback and duplicates after an upgrade) and
claimcheck.handoff_mark (a hand-off's needs_settings against its own project)."""
from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from . import project

MATCH, INERT, MISMATCH = "match", "inert", "mismatch"
INERT_WHEN_EMPTY = ("worker.handoff_checks", "ask_gate.refuse")


def _loaded(cfg: dict, key: str) -> Any:
    from .claimcheck import _config_value   # the one dotted lookup of a live setting
    got = _config_value(cfg, key)
    return None if got is KeyError else got


def readback(cfg: dict, needs: list) -> list[dict]:
    """One row per needed setting: {key, needed, loaded, state}. `cfg` is the layered settings."""
    rows = []
    for need in needs:
        key, eq, raw = str(need).strip().partition("=")
        try:
            want = json.loads(raw) if eq else None
        except ValueError:
            want = raw
        loaded, default = _loaded(cfg, key), _loaded(project.DEFAULT_CONFIG, key)
        if eq and loaded == want:
            state = MATCH
        elif eq:
            state = MISMATCH if loaded not in (None, "", [], {}, default) else INERT
        else:
            state = INERT if loaded in (None, "", [], {}) or loaded == default else MATCH
        rows.append({"key": key, "needed": want if eq else "set", "loaded": loaded, "state": state})
    return rows


def unverified(rows: list[dict]) -> list[dict]:
    return [r for r in rows if r["state"] != MATCH]


def duplicates(cfg: Any, path: str = "") -> list[str]:
    """Dotted keys whose list holds one entry twice (an upgrade that appended what was already there),
    or two dict entries of one name or label."""
    out = []
    if isinstance(cfg, dict):
        for k, v in cfg.items():
            out += duplicates(v, f"{path}.{k}" if path else k)
    elif isinstance(cfg, list):
        seen = set()
        for item in cfg:
            ident = json.dumps(item, sort_keys=True, default=str)
            if isinstance(item, dict):
                ident = str(item.get("name") or item.get("label") or ident)
            if ident in seen:
                out.append(path)
                break
            seen.add(ident)
    return out


def annotate(row: dict, entry: dict, needs: list) -> dict:
    """Add a project's readback to its `ttp deployed` row: its line names duplicates and, when `needs` is
    given, each key not matched, and the row becomes pending (not verified) while one is not."""
    from .overview import PENDING
    base = Path(str(entry.get("dir") or "")) / project.FOLDER
    cfg = project.settings_at(base)
    rows = readback(cfg, needs)
    bad, dups = unverified(rows), duplicates(cfg)
    try:   # a name twice in schedules.json: the daemon rejects the whole file and applies none of it
        dups += duplicates(json.loads((base / "harness" / "schedules.json").read_text()), "schedules.json (rejected whole)")
    except (OSError, ValueError):
        pass
    row["settings"] = {"readback": rows, "duplicates": dups,
                       "inert": [r["key"] for r in readback(cfg, list(INERT_WHEN_EMPTY)) if r["state"] == INERT]}
    notes = [f"{r['key']} {r['state']} (needs {json.dumps(r['needed'])}, loaded {json.dumps(r['loaded'])[:60]})"
             for r in bad] + [f"duplicate entries in {d}" for d in dups]
    if notes:
        row["line"] += "; settings: " + "; ".join(notes)
    if bad and row["state"] < PENDING:
        row["state"] = PENDING
        row["reason"] = "settings not loaded: " + ", ".join(r["key"] for r in bad)
    return row
