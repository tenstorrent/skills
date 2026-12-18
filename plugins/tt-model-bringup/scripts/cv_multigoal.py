#!/usr/bin/env python3
"""Launch the generic computer-vision model-bringup workflow."""

from __future__ import annotations

import pathlib
from typing import Any

from check_model_contract import vision_prompt_plan
from staged_bringup import PROMPTS as PROMPT_ROOT, run_workflow, stage_command

PROMPTS = PROMPT_ROOT / "model_bringup_cv"


def build_command(
    contract_path: pathlib.Path,
    contract: dict[str, Any],
    repo: pathlib.Path,
    runner_args: list[str],
) -> list[str]:
    prompts = [PROMPTS / name for name in vision_prompt_plan(contract)]
    return stage_command(contract_path, contract, repo, runner_args, prompts, workflow="cv")


if __name__ == "__main__":
    raise SystemExit(run_workflow("Plan and run CV bring-up goals.", PROMPTS, vision_prompt_plan, workflow="cv"))
