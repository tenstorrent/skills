---
name: functional-vision
description: Bring up functionally correct single-chip TTNN inference for computer-vision models and vision subgraphs, with upstream-only references, intermediate parity, task metrics, and no mandatory optimization or serving work.
---

# Functional vision bring-up

Implement correct TTNN inference for a validated vision contract. This skill does not optimize,
parallelize, serve or release the model.

## Prerequisites

1. Follow [model-bringup startup](../model-bringup/SKILL.md#startup).
2. Validate `MODEL_DIR/doc/model_contract.json`;
   [resolve required assets when needed](references/validation-gates.md#required-assets).
3. Read [family contracts](references/family-contracts.md).
4. Define the [numerical and semantic evaluation protocol](references/evaluation-protocol.md),
   including the data unit and reducer for each gate, before running acceptance tests.
5. Confirm the fresh output and forbidden read roots.
6. Use `$tt-device-usage` before any device action.

## Functional workflow

1. Reproduce upstream preprocessing and reference inference;
   [run the upstream runtime](references/validation-gates.md#reference-runtime), and
   [establish the input convention independently](references/validation-gates.md#input-preprocessing-provenance)
   before capturing any golden.
2. Instantiate every contract-supported PyTorch configuration.
3. Capture each instantiated model's printed Torch structure.
4. Capture deterministic module-level PyTorch goldens.
5. Inventory shapes, layouts and unsupported operators.
6. Define host preprocessing and postprocessing boundaries.
7. Look for [reusable TTNN blocks](#reusable-ttnn-blocks), then implement the modules with
   intermediate parity tests.
8. Assemble the complete functional inference graph.
9. Compare every declared raw output;
   [align top-k selections](references/validation-gates.md#top-k-selection) before PCC.
10. Validate state reset and sequence behavior when required.
11. [Estimate and run the contract's task metric](references/validation-gates.md#task-evaluation).
12. Run the [real-data check](references/validation-gates.md#real-data-check).
13. Run `$stage-review` and repair every finding.

## Required boundaries

- Default to batch one and single-chip.
- Derive layers, channels, shapes, and queries from configuration.
- Never hardcode values from one selected checkpoint.
- Generic ports must execute every declared configuration.
- Preserve advertised input shapes and output semantics.
- Keep training losses outside inference bring-up.
- Keep initial decode, NMS and grouping host-side.
- Keep initial dataset metrics host-side.
- Never hide unsupported operations behind Torch fallbacks.
- Never call `ttnn.from_torch` inside measured inference.
- Never call `ttnn.to_torch` before declared outputs.
- Do not start fusion, datatype sweeps or optimization.
- Do not start multichip or serving work.

For temporal models, validate an empty-state frame, a stateful next frame and a scene reset. For
iterative models, fix seeds and iteration counts, then compare each iteration. For multimodal
and VLA models, stop after the vision encoder and projector handoff. The composed workflow owns
language generation, integration and actions.

## Reusable TTNN blocks

Check the target checkout for shared modules, dedicated TTNN ops and relevant examples before
implementing a block. Scope the search to the operator or model family and respect the contract's
`paths.forbidden_read_roots`. Resolve example paths on the target revision.

- `ttnn/` and `tests/ttnn/` for operator semantics, supported shapes, dtypes and layouts.
- `models/common/modules/` for shared attention, normalization and projection patterns.
- `models/demos/vision/classification/vit/common/tt/` for patch embedding and encoder wiring.
- `models/demos/vision/detection/rtdetr/tt/` for backbone, encoder and decoder wiring.
- `models/demos/vision/segmentation/segformer/tt/` for overlapping patch embedding,
  spatial-reduction attention and segmentation heads.

When a block from another model fits the target contract, use the
[model-local reuse rule](../model-bringup/SKILL.md#model-local-component-reuse).
Validate the copied block against the target model's upstream intermediates. Use the pinned
upstream runtime and weights for goldens and reference metrics. Record the source and destination
paths, adaptations and parity results in the work log.

## Evidence

Before final review, read [the generated README guide](references/generated-readme.md).
Use the [stage evidence format](../model-bringup/references/stage-evidence.md) for runner checks.
Use the [PCC acceptance policy](../model-bringup/references/pcc-acceptance.md) to classify operator,
block and complete-model comparisons. A below-default threshold requires a passing real-data task
evaluation and the documented contract exception described there.
For PCC checks with random weights or random inputs, include the
[input-control check](../model-bringup/references/stage-evidence.md#input-control-check) in the work log.

Write at the model root:

- `MODEL_DIR/README.md`: package map, runtime flow, tests, evidence and artifact boundaries.

Write under `MODEL_DIR/doc/functional_vision/`:

- `README.md`: commands, results, limitations and artifact paths.
- `work_log.md`: concise stage decisions and failures.
- `parity.json`: declared intermediate and raw-output comparisons.
- `sequence_parity.json`: initial, next-step and reset comparisons for stateful models.
- `task_eval.json`: dataset, metric protocol and results.
- `fallback_audit.txt`: measured-path host fallback audit.

The model contract, golden manifest and `doc/reference/source_manifest.json` remain under
`MODEL_DIR/doc/`. Store generated PyTorch model structures under `MODEL_DIR/doc/reference/`.
Do not copy
weights, datasets, private logs or large tensors into Git.

## Completion

- Every required module has reference parity.
- Every declared configuration passes full-model parity.
- Full raw outputs meet contract thresholds.
- Stateful gates pass when applicable.
- Task metrics meet the contract for every configuration.
- The contract records the input convention with its evidence, and the port's defaults match it.
- The reference scores sensibly on real samples, and the port matches it there.
- Runtime fallback audit is clean.
- Repeated inference is deterministic when expected.
- Root README matches the final generated package.
- Root README discloses every external asset's license status.
- Root README links every supported Torch model structure.
- Every README link resolves to an existing path.
- `$stage-review` returns `clean-pass`.
- Local stage-owned changes are committed but never pushed.
