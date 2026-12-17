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

from check_model_contract import ContractError, load_contract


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


class EvidenceError(ValueError):
    """Required stage evidence is missing, invalid, or below the acceptance bar."""


def _object(value: Any, label: str) -> dict[str, Any]:
    if not isinstance(value, dict):
        raise EvidenceError(f"{label} must be an object")
    return value


def _finite(value: Any) -> bool:
    return type(value) is int or (type(value) is float and math.isfinite(value))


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
                for key in ("metric", "unit"):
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
    parser.add_argument("stage", choices=STAGES)
    parser.add_argument("--contract", default=os.environ.get("MODEL_CONTRACT"))
    parser.add_argument("--model-dir", default=os.environ.get("MODEL_DIR"))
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
        artifact = (model_dir / STAGES[args.stage][0]).resolve()
        if not artifact.is_relative_to(model_dir):
            raise EvidenceError("evidence resolved outside MODEL_DIR")
        evidence = json.loads(artifact.read_text(encoding="utf-8"))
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
