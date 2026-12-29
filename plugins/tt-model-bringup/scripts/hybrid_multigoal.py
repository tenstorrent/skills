#!/usr/bin/env python3
"""Launch a functional multimodal or VLA bring-up."""

from check_model_contract import hybrid_prompt_plan
from staged_bringup import PROMPTS, run_workflow


if __name__ == "__main__":
    raise SystemExit(run_workflow(
        "Plan and run multimodal or VLA bring-up goals.", PROMPTS, hybrid_prompt_plan, workflow="hybrid"
    ))
