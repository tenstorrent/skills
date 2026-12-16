"""A pinned model that cannot take an input type its task carries (`capability_mismatch`).

The chat bridge replaces an image block it cannot pass on with `[image omitted]` (chatbridge._text)
and counts it in its stats (`omitted`); a provider's own error can say an input type is not supported.
A run that ends without a done hand-off after such a marker, on a task whose model the user pinned,
fails the same way on every rerun: the daemon blocks the task without spending an attempt and raises
one event naming the task, the pinned model and the missing input type. The pin stays as the user set it.
"""
from __future__ import annotations

import re

KEY = "omitted_input"   # usage.extra: the input type the run's marker names
CLASS = "capability_mismatch"
_TYPE = r"(?P<{}>[a-z][a-z0-9_-]{{1,23}})"
_BRACKET = re.compile(r"\[" + _TYPE.format("a") + r"(?: input)? omitted\]", re.I)
_SAID = re.compile(r"\b(?:" + _TYPE.format("b") + r" input (?:is |are )?(?:omitted|not supported|unsupported)"
                   r"|(?:does not|doesn't|cannot|can't|do not) (?:support|accept|take) " + _TYPE.format("c")
                   + r" input)\b", re.I)
_NOT_TYPES = {"it", "this", "that", "the", "any", "such", "model", "request", "tool", "tools", "text", "more"}


def missing_input(*texts: str, omitted: dict | None = None) -> str:
    """The input type (lower case, e.g. `image`) a marker says the model did not get, else "". `omitted`: the
    bridge's counts by type (stats()["omitted"]); `texts`: a run's error and last message."""
    for kind, n in sorted((omitted or {}).items()):
        if isinstance(n, (int, float)) and not isinstance(n, bool) and n > 0:
            return str(kind).lower()
    for text in texts:
        for rx in (_BRACKET, _SAID):
            for m in rx.finditer(text or ""):
                kind = next((g for g in m.groupdict().values() if g), "").lower()
                if kind and kind not in _NOT_TYPES:
                    return kind
    return ""


def blocked_text(model: str, kind: str) -> str:
    """The block's reason: the pinned model and the missing input type (the event adds the task)."""
    return (f"{CLASS}: pinned model {model} did not take {kind} input; the pin is kept and the task is not "
            f"re-dispatched to it")
