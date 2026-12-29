#!/usr/bin/env python3
"""Apply a bring-up contract's acceptance rules to stage evidence."""

from __future__ import annotations

import argparse
import hashlib
import json
import math
import operator
import os
import pathlib
import sys
from typing import Any

from check_model_contract import CV_TASK_SCOPE_KEYS, ContractError, load_contract


# Artifact location, required comparisons, and whether to check task metrics.
STAGES = {
    "cv-functional": ("doc/functional_vision/parity.json", ("full_model",), False),
    "cv-sequence": ("doc/functional_vision/sequence_parity.json", ("initial", "next", "reset"), False),
    "cv-eval": ("doc/functional_vision/task_eval.json", ("task_eval",), True),
    "hybrid-integration": ("doc/multimodal/integration.json", ("composed",), False),
    "vla-action": ("doc/action/parity.json", ("upstream_conditioning", "composed"), False),
    "hybrid-eval": ("doc/multimodal/task_eval.json", ("task_eval",), True),
}
OPERATORS = {">=": operator.ge, "<=": operator.le, "==": operator.eq}
CV_BASELINE_FILE = "cv-eval-baseline.json"


class EvidenceError(ValueError):
    """Required stage evidence is missing, invalid, or below the acceptance bar."""


def _object(value: Any, label: str) -> dict[str, Any]:
    if not isinstance(value, dict):
        raise EvidenceError(f"{label} must be an object")
    return value


def _finite(value: Any) -> bool:
    return type(value) is int or (type(value) is float and math.isfinite(value))


def _cv_protocol(contract: dict[str, Any]) -> dict[str, Any]:
    validation = contract["validation"]
    keys = ("acceptance", "dataset", "preprocessing", "postprocessing", "raw_outputs", "metrics")
    return {
        "config_scope": contract["model"].get("config_scope"),
        **{key: validation.get(key) for key in keys},
    }


def _protocol_digest(protocol: dict[str, Any]) -> str:
    return hashlib.sha256(json.dumps(protocol, sort_keys=True).encode("utf-8")).hexdigest()


def _has_cv_scope(contract: dict[str, Any]) -> bool:
    rules = contract["validation"]["acceptance"].values()
    return all(all(key in rule for key in CV_TASK_SCOPE_KEYS) for rule in rules)


def freeze_cv_protocol(contract: dict[str, Any], path: pathlib.Path) -> None:
    if contract["model"]["category"] != "vision" or not _has_cv_scope(contract):
        raise EvidenceError("new CV runs must declare data_unit and reducer for every task gate")
    protocol = _cv_protocol(contract)
    try:
        with path.open("x", encoding="utf-8") as stream:
            json.dump(protocol, stream, sort_keys=True, indent=2)
            stream.write("\n")
    except FileExistsError:
        if json.loads(path.read_text(encoding="utf-8")) != protocol:
            raise EvidenceError("frozen CV protocol already exists with different rules") from None


def check_cv_revision(
    contract: dict[str, Any],
    baseline: pathlib.Path | None,
    report: dict[str, Any],
    artifact: pathlib.Path,
    model_dir: pathlib.Path,
) -> None:
    if baseline is None or not baseline.is_file():
        if _has_cv_scope(contract):
            raise EvidenceError("structured CV evaluation requires the stage 01 protocol baseline")
        return
    if not _has_cv_scope(contract):
        raise EvidenceError("task scope is missing from a frozen CV protocol")
    previous = _object(json.loads(baseline.read_text(encoding="utf-8")), "CV protocol baseline")
    current = _cv_protocol(contract)
    if previous == current:
        return

    revision = report.get("protocol_revision")
    original_digest = _protocol_digest(previous)
    current_digest = _protocol_digest(current)
    if (
        not isinstance(revision, dict)
        or revision.get("previous_sha256") != original_digest
        or revision.get("current_sha256") != current_digest
    ):
        raise EvidenceError(
            "changed CV protocol requires a protocol_revision record with "
            f"previous_sha256={original_digest} and current_sha256={current_digest}"
        )
    timing = revision.get("timing")
    if timing not in ("before-results", "after-results"):
        raise EvidenceError("protocol_revision.timing must be before-results or after-results")
    fields = ["reason", "timing_evidence"]
    if timing == "after-results":
        fields.extend(("operator_message", "previous_evidence"))
    for field in fields:
        value = revision.get(field)
        if not isinstance(value, str) or not value.strip():
            raise EvidenceError(f"protocol_revision.{field} is required")
    if timing == "after-results":
        relative = pathlib.Path(revision["previous_evidence"])
        preserved = (model_dir / relative).resolve()
        if (
            relative.is_absolute()
            or not preserved.is_relative_to(model_dir)
            or preserved == artifact
            or not preserved.is_file()
        ):
            raise EvidenceError("protocol_revision.previous_evidence must name a preserved artifact inside MODEL_DIR")


def validate_stage_evidence(
    stage: str, contract: dict[str, Any], contract_sha256: str, evidence: Any
) -> None:
    _, cases, task_eval = STAGES[stage]
    validation = contract["validation"]
    configs = contract["model"].get("config_scope", {}).get("configs", ["default"])
    outputs = validation["raw_outputs"]
    if task_eval:
        outputs = [*outputs, *validation["metrics"]]
    if contract["model"]["category"] == "vla":
        if stage == "hybrid-integration":
            outputs = validation["stage_outputs"]["integration"]
        elif stage == "vla-action":
            outputs = validation["stage_outputs"]["action"]

    report = _object(evidence, "evidence")
    if report.get("contract_sha256") != contract_sha256:
        raise EvidenceError("contract_sha256 does not match the supplied model contract")
    match_fields = ("metric", "unit")
    if stage == "cv-eval" and _has_cv_scope(contract):
        match_fields += CV_TASK_SCOPE_KEYS
    configurations = _object(report.get("configurations"), "configurations")
    for config in map(str.strip, configs):
        comparisons = _object(configurations.get(config), f"configuration {config!r}")
        for case in cases:
            scope = f"{config}/{case}"
            comparison = _object(comparisons.get(case), scope)
            if task_eval:
                count = comparison.get("sample_count")
                if type(count) is not int or count <= 0:
                    raise EvidenceError(f"{scope}.sample_count must be a positive integer")
            results = _object(comparison.get("results"), f"{scope}.results")
            for name in map(str.strip, outputs):
                label = f"{scope}/{name}"
                row = _object(results.get(name), label)
                rule = validation["acceptance"][name]
                for key in match_fields:
                    expected = rule[key].strip()
                    if row.get(key) != expected:
                        raise EvidenceError(f"{label}: expected {key} {expected!r}")
                measured = row.get("value")
                threshold = rule["value"]
                if not _finite(measured) or not _finite(threshold):
                    raise EvidenceError(f"{label}: measurement and threshold must be finite numbers")
                metric = rule["metric"].strip()
                comparison_operator = rule["operator"].strip()
                if (
                    (metric in {"pcc", "cosine_similarity"} and not -1 <= measured <= 1)
                    or (metric == "exact" and measured not in {0, 1})
                    or (comparison_operator == "<=" and measured < 0)
                ):
                    raise EvidenceError(f"{label}: {metric} measurement is outside its valid range")
                if not OPERATORS[comparison_operator](measured, threshold):
                    raise EvidenceError(f"{label}: {measured} does not satisfy {comparison_operator} {threshold}")


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("stage", choices=(*STAGES, "cv-reference"))
    parser.add_argument("--contract", default=os.environ.get("MODEL_CONTRACT"))
    parser.add_argument("--model-dir", default=os.environ.get("MODEL_DIR"))
    log_dir = os.environ.get("MULTIGOAL_LOG_DIR")
    parser.add_argument(
        "--baseline", type=pathlib.Path, default=pathlib.Path(log_dir) / CV_BASELINE_FILE if log_dir else None
    )
    args = parser.parse_args()

    if not args.contract or not args.model_dir:
        print("checker error: MODEL_CONTRACT and MODEL_DIR are required", file=sys.stderr)
        return 3
    repo = pathlib.Path.cwd()
    try:
        contract_path = pathlib.Path(args.contract)
        contract = load_contract(contract_path)
        digest = hashlib.sha256(contract_path.read_bytes()).hexdigest()
        model_dir = pathlib.Path(args.model_dir).resolve()
        expected_dir = (repo / contract["paths"]["target_dir"]).resolve()
        if model_dir != expected_dir or not model_dir.is_relative_to(repo):
            raise ContractError("MODEL_DIR must match the contract's target_dir inside the checkout")
    except (OSError, ValueError) as exc:
        print(f"checker error: {exc}", file=sys.stderr)
        return 3

    try:
        if args.stage == "cv-reference":
            if args.baseline is None:
                raise EvidenceError("--baseline or MULTIGOAL_LOG_DIR is required")
            freeze_cv_protocol(contract, args.baseline)
            print(f"CV task protocol frozen: {args.baseline} (sha256={_protocol_digest(_cv_protocol(contract))})")
            return 0
        artifact = (model_dir / STAGES[args.stage][0]).resolve()
        if not artifact.is_relative_to(model_dir):
            raise EvidenceError("evidence resolved outside MODEL_DIR")
        evidence = json.loads(artifact.read_text(encoding="utf-8"))
        if args.stage == "cv-eval":
            check_cv_revision(contract, args.baseline, _object(evidence, "evidence"), artifact, model_dir)
        validate_stage_evidence(args.stage, contract, digest, evidence)
    except (OSError, ValueError) as exc:
        print(f"{args.stage} evidence failed: {exc}", file=sys.stderr)
        return 2

    print(f"{args.stage} evidence passed: {artifact}")
    return 0


if __name__ == "__main__":
    try:
        status = main()
    except Exception as exc:
        # Exit 1 would be interpreted as an advisory model failure by multigoal.
        print(f"checker error: {exc}", file=sys.stderr)
        status = 3
    raise SystemExit(status)
