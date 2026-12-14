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

from . import alerts, machines, relay

KEY = "credential_classes"
KINDS = {"box_local": "a key or credential made on or for the box itself, never copied from another machine"}
BOX_TAGS = ("serving",)
# A box-local key is a key whose qualifier is one of _OK_KEYS (or none), with no other class of credential the held
# rule (relay.held_match) or _OTHER finds anywhere in the text (an account, a gateway, deploy or shared key, an
# owner's or laptop's key), and no copy.
_KEY = re.compile(r"(?:([\w'-]+)\s+)?\bkeys?\b", re.I)
_OK_KEYS = {"a", "an", "the", "its", "own", "new", "ssh", "host", "tls", "filter", "test", "box-local", "local",
            "serving", "box", "boxes", "create", "make", "generate", "mint", "add", "install", "use", "provision",
            "and", "or", "more", "of", "any", "these", "those", "their", "box's", "needs", "need", "keys", "key"}
_CRED = re.compile(r"\bcredentials?\b", re.I)
_OTHER = re.compile(r"\b(?:git ?hub|gh|git ?lab|hugging ?face|hf|anthropic|claude|openai|aws|gcp|azure|"
                    r"cloud|personal|accounts?|vendors?|slack|jira|gateway|deploy\w*|access|api|signing|licen[cs]es?|"
                    r"shared|team|org|company|master|root|registry|service|my|mine|laptops?|human)\b|\b(?:owner|user)'s",
                    re.I)
_COPY = re.compile(r"\b(?:cop(?:y|ies|ied|ying)|sync\w*|transfer\w*|forward\w*|mov(?:e|ed|es|ing)|mirror\w*)\b", re.I)


def screen(text: str) -> str:
    """Why `text` goes beyond a box-local key (another class of credential, money, or a copy between
    machines), else ""."""
    for m in _KEY.finditer(text):
        if m[1] and m[1].lower() not in _OK_KEYS:
            return f"\"{m[0]}\" is another kind of key than a box-local one"
    cls, words = relay.held_match(_KEY.sub(" ", _CRED.sub(" ", text)))
    if cls:
        return f"\"{words}\" is {relay.HELD[cls]}, not a box-local key"
    if m := _OTHER.search(text):
        return f"\"{m[0]}\" is another class of credential or an owner's key, not a box-local one"
    if m := _COPY.search(text):
        return f"\"{m[0]}\" copies between machines, which a box-local class never covers"
    return ""


def keys_only(text: str) -> bool:
    """Whether `text` is a box-local key step: it names a key or credential and goes no further (screen)."""
    return bool(_KEY.search(text) or _CRED.search(text)) and not screen(text)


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
    entry = known.get(box)
    return next((r for r in db.kv(KEY, []) or [] if entry and r.get("credential") == kind
                 and r.get("boxes") == "serving" and alerts.serving_machine(entry)), None)


def covered_boxes(db, kind: str = "box_local") -> frozenset[str]:
    """The registry boxes the standing classes cover for credential `kind`."""
    known = machines.load()
    return frozenset(b for b in known if standing(db, b, kind, known))


def named(text: str, names: set[str], known: dict | None = None) -> set[str]:
    """The lower-case boxes `text` names: `names` (the scope names the caller found) and every registry box in it."""
    known = machines.load() if known is None else known
    return names | {b.lower() for b in known if re.search(rf"(?<![\w-]){re.escape(b)}(?![\w-])", text, re.I)}


def member(db, text: str, names: set[str]) -> bool:
    """Whether `text`, naming the boxes `names` (the caller's scope names), is a box-local key step that a
    standing class covers (the hard gate (c) of relay.HELD does not hold it): a key step that goes no further
    (keys_only), naming only covered boxes."""
    covered = {b.lower() for b in covered_boxes(db)}
    return keys_only(text) and bool(covered) and named(text, names) <= covered


def answered(db, facts, text: str = "", names: set[str] = frozenset(), known: dict | None = None) -> str:
    """Why an ask whose structured `credential` facts ({kind, box}) a standing class covers is already
    answered, else "". Any other kind (a copied key, a token) is not covered. While a class stands, an ask
    in the credential class without the facts is sent back for them (kind `other` for any other credential)."""
    if not isinstance(facts, dict):
        if (db.kv(KEY, []) or []) and (_KEY.search(text) or _CRED.search(text)) and relay.held_class(text) == "gate":
            return ("a credential ask needs `credential` {kind, box} while the owner's standing class exists, so "
                    "it can be checked against it (kind `other` when it is no box-local key)")
        return ""
    rec = standing(db, str(facts.get("box") or ""), str(facts.get("kind") or ""), known)
    if not rec or not keys_only(text) or named(text, names, known) != {str(facts.get("box") or "").lower()}:
        return ""
    return (f"the owner answered this class ({rec['cite']}: \"{rec['words']}\"): {KINDS[rec['credential']]}, on any "
            f"box tagged {rec['boxes']}, and {facts['box']} is one. Proceed with the step from a task, memory_add "
            "the decision citing those words, and tell the relayer what you did")
