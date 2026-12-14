# SPDX-FileCopyrightText: © 2026 Tenstorrent USA, Inc.
# SPDX-License-Identifier: Apache-2.0
"""Standing credential classes: the owner's own words let one class of credential go to one class of box.

A class is a structured record, never matched by charter wording: `credential` is a kind in KINDS and
`boxes` a machine-registry tag in BOX_TAGS. It is made only by a charter_update sent with `covers` that
rests on a user message (check; the owner's agent's order alone never creates one) and stored in kv KEY with
the owner's cite and words. Membership is a fact of the registry (a box tagged `serving`), so a box the owner
later orders to serve joins without a new word. Every other class of credential (a token for GitHub, Hugging
Face, Anthropic, a cloud or personal account, a key copied between machines, money) stays with the owner:
a text that names one, or a copy, is refused (screen).

Readers: the Restrictions gate (coordinator._ordered_work: a scoped exception on a covered box passes) and
the ask gate (answered: an ask_user whose `credential` facts a standing class covers is refused as answered).
"""
from __future__ import annotations

import re

from . import machines, relay

KEY = "credential_classes"
KINDS = {"box_local": "a key or credential made on or for the box itself, never copied from another machine"}
BOX_TAGS = ("serving",)
# The words of a box-local key that are no other class of credential; anything else the held rule
# (relay.held_match) finds in the text, or any copy, keeps the text with the owner.
_KEY_WORDS = re.compile(r"(?<!api )(?<!api-)(?<!api_)\b(?:ssh[- ])?keys?\b|\bcredentials?\b", re.I)
_ACCOUNTS = re.compile(r"\b(?:git ?hub|gh|git ?lab|hugging ?face|hf|anthropic|claude|openai|aws|gcp|azure|cloud|"
                       r"personal|accounts?|vendors?|registry|slack|jira)\b", re.I)
_COPY = re.compile(r"\b(?:cop(?:y|ies|ied|ying)|sync\w*|transfer\w*|forward\w*|mov(?:e|ed|es|ing)|mirror\w*)\b", re.I)


def screen(text: str) -> str:
    """Why `text` goes beyond a box-local key (another class of credential, money, or a copy between
    machines), else ""."""
    cls, words = relay.held_match(_KEY_WORDS.sub(" ", text))
    if cls:
        return f"\"{words}\" is {relay.HELD[cls]}, not a box-local key"
    if m := _ACCOUNTS.search(text):
        return f"\"{m[0]}\" is an account's credential, not a box-local key"
    if m := _COPY.search(text):
        return f"\"{m[0]}\" copies between machines, which a box-local class never covers"
    return ""


def check(covers, text: str) -> dict:
    """The validated `covers` facts of a class exception sending `text`, or ValueError."""
    if not (isinstance(covers, dict) and covers.get("credential") in KINDS and covers.get("boxes") in BOX_TAGS):
        raise ValueError(f"`covers` must be {{credential: one of {', '.join(KINDS)}, boxes: one of "
                         f"{', '.join(BOX_TAGS)}}} (a registry tag)")
    if why := screen(text):
        raise ValueError(f"the text goes beyond that class: {why}")
    return {"credential": covers["credential"], "boxes": covers["boxes"]}


def record(db, covers: dict, cite: str, words: str) -> None:
    """Store a class the user's words made (once per credential and box class)."""
    held = db.kv(KEY, []) or []
    if not any(r.get("credential") == covers["credential"] and r.get("boxes") == covers["boxes"] for r in held):
        db.set_kv(KEY, [*held, {**covers, "cite": cite.strip(), "words": " ".join(words.split())[:400]}])


def standing(db, box: str, kind: str, known: dict | None = None) -> dict | None:
    """The class record covering credential `kind` on registry box `box`, else None."""
    known = machines.load() if known is None else known
    try:
        tags = set(machines.tag_list((known.get(box) or {}).get("tags")))
    except ValueError:
        return None
    return next((r for r in db.kv(KEY, []) or [] if r.get("credential") == kind and r.get("boxes") in tags), None)


def covered_boxes(db, kind: str = "box_local") -> frozenset[str]:
    """The registry boxes the standing classes cover for credential `kind`."""
    known = machines.load()
    return frozenset(b for b in known if standing(db, b, kind, known))


def answered(db, facts, known: dict | None = None) -> str:
    """Why an ask whose structured `credential` facts ({kind, box}) a standing class covers is already
    answered, else "". Any other kind (a copied key, a token) is not covered."""
    if not isinstance(facts, dict):
        return ""
    rec = standing(db, str(facts.get("box") or ""), str(facts.get("kind") or ""), known)
    if not rec:
        return ""
    return (f"the owner answered this class ({rec['cite']}: \"{rec['words']}\"): {KINDS[rec['credential']]}, on any "
            f"box tagged {rec['boxes']}, and {facts['box']} is one. Proceed with the step from a task, memory_add "
            "the decision citing those words, and tell the relayer what you did")
