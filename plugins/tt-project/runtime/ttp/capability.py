"""A pinned model that cannot take an input type its task carries (`capability_mismatch`).

Two ways to know, neither naming a model or an input type itself:
- a declaration: `runner.model_inputs` maps a model to the input types it accepts, and a task spec's
  `needs_input: <type>[, <type>]` line names what the task carries. A pinned model that declares its types
  without one the task needs is not dispatched (`lacks`). A model with no entry is unknown, and unknown
  never blocks.
- a marker: a failed run whose provider error says an input type is `[<type> omitted]` or not supported
  (`missing_input`), on a model the user pinned, fails the same way on every rerun.
Either way the task is blocked without spending an attempt and one coordinator event names the task, the
pinned model and the missing input type; the pin stays as the user set it.
"""
from __future__ import annotations

import re

KEY = "omitted_input"   # usage.extra: the input type the run's error names
CLASS = "capability_mismatch"
_TYPE = r"(?P<{}>[a-z][a-z0-9_-]{{1,23}})"
_BRACKET = re.compile(r"\[" + _TYPE.format("a") + r"(?: input)? omitted\]", re.I)
_SAID = re.compile(r"\b(?:" + _TYPE.format("b") + r" input (?:is |are )?(?:omitted|not supported|unsupported)"
                   r"|(?:does not|doesn't|cannot|can't|do not) (?:support|accept|take) " + _TYPE.format("c")
                   + r" input)\b", re.I)
_NOT_TYPES = {"it", "this", "that", "the", "any", "such", "model", "request", "tool", "tools", "text", "more"}
_NEEDS = re.compile(r"^[ \t]*(?:[-*][ \t]+)?needs_input:[ \t]*(.+)$", re.I | re.M)


def missing_input(error: str) -> str:
    """The input type (lower case) a provider's error says the model did not get, else ""."""
    for rx in (_BRACKET, _SAID):
        for m in rx.finditer(error or ""):
            kind = next((g for g in m.groupdict().values() if g), "").lower()
            if kind and kind not in _NOT_TYPES:
                return kind
    return ""


def needs_input(spec: str | None) -> list[str]:
    """The input types a spec's `needs_input:` lines name: the first word of each comma-separated item
    (lower case, in order, once each); a note after it, as in `image (the screenshots)`, is ignored."""
    out: list[str] = []
    for line in _NEEDS.findall(spec or ""):
        for item in line.lower().split(","):
            kind = re.sub(r"^(?:and\s+)?([a-z0-9_-]+).*$", r"\1", item.strip(), flags=re.S)
            if re.fullmatch(r"[a-z0-9_-]+", kind) and kind not in out:
                out.append(kind)
    return out


def declared(cfg: dict, model: str) -> set[str] | None:
    """The input types `runner.model_inputs` lists for `model`; None when it lists none (unknown)."""
    types = ((cfg.get("runner") or {}).get("model_inputs") or {}).get(model)
    return {str(t).lower() for t in types} if isinstance(types, (list, tuple)) and types else None


def lacks(cfg: dict, task: dict) -> str:
    """The first input type a pinned task needs that its pinned model's declaration leaves out, else ""."""
    model = str(task.get("model") or "")
    have = declared(cfg, model) if model else None
    return next((t for t in needs_input(task.get("spec")) if have is not None and t not in have), "")


def problem(value) -> str:
    """Why `runner.model_inputs` is not a map of model to a list of input type names, else ""."""
    if value in (None, {}):
        return ""
    if not isinstance(value, dict) or not all(
            isinstance(k, str) and isinstance(v, list) and all(isinstance(t, str) and t for t in v)
            for k, v in value.items()):
        return "give each model a list of the input types it accepts, e.g. {\"model-name\": [\"image\"]}"
    return ""


def blocked_text(model: str, kind: str) -> str:
    """The block's reason: the pinned model and the missing input type (the event adds the task)."""
    return (f"{CLASS}: pinned model {model} does not take {kind} input; the pin is kept and the task is not "
            f"dispatched to it")


def remedy(kind: str) -> str:
    return f"Choose a model that takes {kind} input (task_update) or drop the {kind} input, then requeue it."
