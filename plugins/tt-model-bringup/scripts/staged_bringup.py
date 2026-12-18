"""Shared contract-based launcher for vision and hybrid bring-up."""

from __future__ import annotations

import argparse
import pathlib
import subprocess
import sys
from collections.abc import Callable
from typing import Any

from check_model_contract import (
    ContractError,
    load_contract,
    validate_reference_checkout,
    validate_weight_identity,
)

ROOT = pathlib.Path(__file__).resolve().parents[1]
PROMPTS = ROOT / "prompts"
LAUNCHER_OPTIONS = ("--repo", "--bringup-workflow", "--bringup-contract")


def reject_launcher_overrides(runner_args: list[str], replacements: dict[str, str]) -> None:
    # Match the runner's argparse syntax, including --option=value and abbreviations.
    parser = argparse.ArgumentParser(add_help=False)
    for option in LAUNCHER_OPTIONS:
        parser.add_argument(option)
    parser.add_argument("--replace", action="append", default=[])
    options, _ = parser.parse_known_args(runner_args)
    for option in LAUNCHER_OPTIONS:
        if getattr(options, option[2:].replace("-", "_")) is not None:
            raise ContractError(f"{option} is set by the launcher and cannot be passed after --")
    for replacement in options.replace:
        key, _, _ = replacement.partition("=")
        if key in replacements:
            raise ContractError(f"--replace {key} is set by the model contract and cannot be passed after --")


def stage_command(
    contract_path: pathlib.Path,
    contract: dict[str, Any],
    repo: pathlib.Path,
    runner_args: list[str],
    prompts: list[pathlib.Path],
    *,
    workflow: str,
) -> list[str]:
    for path in prompts:
        if not path.is_file():
            raise ContractError(f"missing workflow prompt: {path}")

    model = contract["model"]
    replacements = {
        "MODEL_CONTRACT": str(contract_path),
        "MODEL_DIR": contract["paths"]["target_dir"],
        "MODEL_NAME": model["name"],
        "UPSTREAM_REPO": model["source_repository"],
        "UPSTREAM_REVISION": model["source_revision"],
        "TASK_FAMILY": model["task"],
    }
    if model["category"] == "vla":
        replacements["ACTION_MODE"] = contract["execution"]["action_mode"]
    reject_launcher_overrides(runner_args, replacements)
    command = [sys.executable, str(ROOT / "scripts" / "multigoal"), *map(str, prompts), "--repo", str(repo)]
    for key, value in replacements.items():
        command.extend(["--replace", f"{key}={value}"])
    return [*command, *runner_args, "--bringup-workflow", workflow, "--bringup-contract", str(contract_path)]


def run_workflow(
    description: str,
    prompt_root: pathlib.Path,
    plan: Callable[[dict[str, Any]], list[str]],
    *,
    workflow: str,
) -> int:
    parser = argparse.ArgumentParser(description=description)
    parser.add_argument("--contract", required=True, type=pathlib.Path)
    parser.add_argument("--repo", type=pathlib.Path, default=pathlib.Path.cwd())
    parser.add_argument("--print-plan", action="store_true")
    parser.add_argument("runner_args", nargs=argparse.REMAINDER, help="Arguments after -- go to multigoal.")
    args = parser.parse_args()

    repo = args.repo.resolve()
    contract_path = (repo / args.contract).resolve()
    runner_args = args.runner_args[1:] if args.runner_args[:1] == ["--"] else args.runner_args
    try:
        contract = load_contract(contract_path)
        names = plan(contract)
        command = stage_command(
            contract_path, contract, repo, runner_args, [prompt_root / name for name in names], workflow=workflow
        )
        if args.print_plan:
            validate_reference_checkout(contract, repo)
            validate_weight_identity(contract, repo)
    except (ContractError, OSError) as exc:
        print(f"Bring-up workflow rejected: {exc}", file=sys.stderr)
        return 2

    if args.print_plan:
        print("\n".join(names))
        return 0
    return subprocess.call(command)
