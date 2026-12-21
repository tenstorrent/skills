---
"tt-metal-qb2-model-bringup": minor
"tt-skills": minor
---

Add the optional `tt-metal-qb2-model-bringup` plugin: an unattended, time-budgeted bring-up of a
Hugging Face LLM on a QB2 in tt-metal. The `start-bringup` skill agrees the run spec with the user
and runs the bring-up in the user's session by default, or detached in tmux, where a watcher keeps
it alive and stops it at its budget. The run writes its own fused programs and kernels,
steered by the DRAM floor, and checks accuracy against fp32, vLLM serving and
evals against the model card.

- `start-bringup`, `speed`, `accuracy`, `served-speed`, `served-check`, `vllm-serving`, `evals`, `device-jobs`,
  `model-contract` and `ttnn-traps` skills.
- `launcher/`: host prep, run start and watcher for a detached run; not read by the run.
- Run spec with budget, batch sizes, contexts, evals and the speed target.

Used on GLM-4.7-Flash, Qwen3.8-Flash-Next, Hy4-flash-FP8, Qwen4-35B-A3B and Inkling 2 Mini with
pre-release versions; the pull request lists the measured results.

The finder catalogue lists `tt-metal-qb2-model-bringup`.
