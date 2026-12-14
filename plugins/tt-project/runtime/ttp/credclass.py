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
# A box-local key step is a sentence naming a key or credential made only of the words in _WORDS and registry
# or scope names (an unknown word, a "from" or a possessive other than the box's own, fails closed), with no other
# class of credential the held rule (relay.held_match) or _OTHER finds anywhere in the text, and no copy or money.
_KEY = re.compile(r"(?:([\w'-]+)\s+)?\bkeys?\b", re.I)
_CRED = re.compile(r"\bcredentials?\b", re.I)
_WORDS = frozenset("""a an the its their these those this that it them they we you i me and or but so because since
as if when while then also still not no never cannot can't can may might must should will would could shall do does
did is are was were be been to on in at for with without by into onto up out over under until before
after need needs needed want wants require requires required serve serves serving served ordered order orders told
go ahead yes ok okay please proceed approve approved make makes made making create creates created creating
generate generates generated mint add adds added install installs installed installing provision
provisions provisioned key keys credential credentials ssh tls host hosts box boxes box's machine machines node nodes
server servers local box-local own new more any all every each other another same one two worker workers agent
agents coordinator task tasks run running start boot work works working""".split())
_OTHER = re.compile(r"\b(?:git ?hub|gh|git ?lab|hugging ?face|hf|anthropic|claude|openai|aws|gcp|azure|"
                    r"cloud|personal|accounts?|vendors?|slack|jira|gateway|deploy\w*|access|api|signing|licen[cs]es?|"
                    r"shared|team|org|company|master|root|registry|service|my|mine|laptops?|human|"
                    r"buy|bought|pay\w*|charg\w*|cards?|purchas\w*|spen[dt]\w*|budgets?|costs?|funds?|usd|dollars?|"
                    r"invoices?|subscri\w*|domains?)\b|\b(?:owner|user)'s|[$€£]", re.I)
_COPY = re.compile(r"\b(?:cop(?:y|ies|ied|ying)|sync\w*|transfer\w*|forward\w*|mov(?:e|ed|es|ing)|mirror\w*|from)\b", re.I)
# the source cite a text ends with
_CITE = re.compile(r"\s*\((?:user msg #\d+|(?:relayer-ordered|owner-record)(?:, msg #\d+)?)\)")
_LIST = re.compile(r"\0(?:\s*(?:,\s*(?:(?:and|or)\s+)?|(?:and|or)\s+)\0)+")
_SENTENCE = re.compile(r"[.;!?\n]+(?=\s|$)")


def _known(names, known: dict | None) -> frozenset[str]:
    known = machines.load() if known is None else known
    return frozenset(n.lower() for n in (*names, *known))


def screen(text: str, names=frozenset(), known: dict | None = None, strict: bool = True) -> str:
    """Why `text` goes beyond a box-local key (another class of credential, money, a copy between machines, or
    a word a key step may not carry, unless not `strict`: the user's own free words), else ""."""
    text, boxes = _CITE.sub("", text), _known(names, known)
    names_re = re.compile(r"(?<![\w-])(?:" + "|".join(map(re.escape, sorted(boxes, key=len, reverse=True))) +
                          r")(?:'s)?(?![\w-])", re.I) if boxes else None
    for sent in _SENTENCE.split(text):
        if strict:
            sent = names_re.sub("\0", sent) if names_re else sent
            if len(re.findall("\0", _LIST.sub("\0", sent))) > 1:
                return "a key step names one box, or a plain list of them, never a key from one box on another"
            for w in re.findall(r"[\w][\w'-]*", sent):
                if w.lower() not in _WORDS and not w.isdigit():
                    return f"\"{w}\" is a word a box-local key step does not carry"
    cls, words = relay.held_match(_KEY.sub(" ", _CRED.sub(" ", text)))
    if cls:
        return f"\"{words}\" is {relay.HELD[cls]}, not a box-local key"
    if m := _OTHER.search(text):
        return f"\"{m[0]}\" is another class of credential, money or an owner's key, not a box-local one"
    if m := _COPY.search(text):
        return f"\"{m[0]}\" copies between machines, which a box-local class never covers"
    return ""


_CLASSWORD = re.compile(r"\b(?:any|every|all|each)\b", re.I)
_NEGATED = re.compile(r"\b(?:no|not|never|cannot)\b|n't\b", re.I)


def keys_only(text: str, names=frozenset(), known: dict | None = None) -> bool:
    """Whether `text` is a box-local key step: it names a key or credential and goes no further (screen)."""
    return bool(_KEY.search(text) or _CRED.search(text)) and not screen(text, names, known)


def check(covers, text: str, said: str = "") -> dict:
    """The validated `covers` facts of a class exception sending `text` on the user's words `said`, or
    ValueError. The words themselves must name a key or credential and go to no other class (an owner's
    "go ahead" makes no class)."""
    if not (isinstance(covers, dict) and covers.get("credential") in KINDS and covers.get("boxes") in BOX_TAGS):
        raise ValueError(f"`covers` must be {{credential: one of {', '.join(KINDS)}, boxes: one of "
                         f"{', '.join(BOX_TAGS)}}} (a registry tag)")
    if why := screen(text):
        raise ValueError(f"the text goes beyond that class: {why}")
    if (not (_KEY.search(said) or _CRED.search(said)) or not _CLASSWORD.search(said) or _NEGATED.search(said)
            or named(said, set()) or (why := screen(said, strict=False))):
        raise ValueError("the cited words of the user must say yes to keys for a class of boxes (any, every, all) "
                         "and name no box, no other class of credential and no refusal"
                         + (f": {why}" if said and why else ""))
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
    return keys_only(text, names) and bool(covered) and named(text, names) <= covered


def answered(db, facts, text: str = "", names: set[str] = frozenset(), known: dict | None = None) -> str:
    """Why an ask whose structured `credential` facts ({kind, box}) a standing class covers is already
    answered, else "". Any other kind (a copied key, a token) is not covered. While a class stands, an ask
    in the credential class without the facts is sent back for them (kind `other` for any other credential)."""
    if not isinstance(facts, dict):
        if (db.kv(KEY, []) or []) and keys_only(text, names, known) and relay.held_class(text) == "gate":
            return ("a credential ask needs `credential` {kind, box} while the owner's standing class exists, so "
                    "it can be checked against it (kind `other` when it is no box-local key)")
        return ""
    rec = standing(db, str(facts.get("box") or ""), str(facts.get("kind") or ""), known)
    if not rec or not keys_only(text, names, known) or named(text, names, known) - {str(facts.get("box") or "").lower()}:
        return ""
    return (f"the owner answered this class ({rec['cite']}: \"{rec['words']}\"): {KINDS[rec['credential']]}, on any "
            f"box tagged {rec['boxes']}, and {facts['box']} is one. Proceed with the step from a task, memory_add "
            "the decision citing those words, and tell the relayer what you did")
