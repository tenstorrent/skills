# CV, Hybrid and VLA stage evidence

The runner checks numeric evidence after each gated goal. Bind each report to the exact model
contract using the SHA-256 of the contract file. Use the declared configuration names. A legacy
schema-one contract without configuration names uses `default`.

```json
{
  "contract_sha256": "<64-character SHA-256 of model_contract.json>",
  "configurations": {
    "tiny": {
      "full_model": {
        "results": {
          "logits": {"metric": "pcc", "unit": "ratio", "value": 0.997}
        }
      }
    }
  }
}
```

For every expected comparison include each required result. Use the metric and unit declared
for that result in `validation.acceptance`. Report the measured value, such as PCC or the
absolute difference between upstream and TTNN task scores. The checker reads the operator and
threshold from the contract. Select and justify that threshold with the
[PCC acceptance policy](pcc-acceptance.md). Keep detailed commands, samples and per-step evidence
in the work log.

| Stage | Artifact relative to `MODEL_DIR` | Comparisons | Required results |
| --- | --- | --- | --- |
| CV 03 functional model | `doc/functional_vision/parity.json` | `full_model` | All raw outputs |
| CV 04 stateful sequence | `doc/functional_vision/sequence_parity.json` | `initial`, `next`, `reset` | All raw outputs, including any declared recurrent state |
| CV 05 task evaluation | `doc/functional_vision/task_eval.json` | `task_eval` | All raw outputs and task metrics |
| Hybrid 04 integration | `doc/multimodal/integration.json` | `composed` | All raw outputs for multimodal. For VLA, the `stage_outputs.integration` subset. |
| VLA 05 action | `doc/action/parity.json` | `upstream_conditioning`, `composed` | The `stage_outputs.action` subset in both comparisons |
| Hybrid 06 task evaluation | `doc/multimodal/task_eval.json` | `task_eval` | All raw outputs and task metrics |

`task_eval` also requires a positive integer `sample_count` alongside `results`. Record both
raw-output comparisons and task scores from the evaluation run. Keep the dataset split and
sample selection identical across the reference and TTNN runs.

## CV task protocol

For new CV runs, the stage 01 check freezes the task protocol in `cv-eval-baseline.json` inside the
runner log directory. This records the dataset, transforms, outputs, metrics and acceptance rules
before task results are available. For manual staged runs, invoke `check_stage_evidence.py
cv-reference --contract <contract> --model-dir <model-dir> --baseline <path>` at the end of stage 01
and pass the same baseline path to `cv-eval`. Keep the baseline across resumes.

Add the actual `data_unit` and `reducer` to each stage 05 result row. For example, a PCC result
pooled per volume and minimized across volumes uses:

```json
{"metric": "pcc", "unit": "ratio", "value": 0.998, "data_unit": "volume", "reducer": "min"}
```

The checker matches the reported scope to the contract rule before applying its threshold.
Keep the pairing, masks, unit coverage and diagnostics alongside the results as described in
the [evaluation protocol](../../functional-vision/references/evaluation-protocol.md).

When the frozen protocol and current contract differ, include a top-level `protocol_revision`
record in the stage 05 report. Include `previous_sha256` and `current_sha256` as reported by
the checker, `reason`, `timing` (`before-results` or `after-results`), and `timing_evidence`
pointing to the run evidence that establishes when the decision was made. After results,
also include `operator_message` identifying the explicit approval and `previous_evidence` as
a path within `MODEL_DIR` to the preserved original output or report. The checker validates
the record and its protocol bindings. Stage review verifies the calculation, chronology and
actual approval. Existing runs without structured task rules or a frozen baseline retain the
prior scalar check and review process.

## Input-control check

For each configuration validated with random weights or random inputs, pair the normal PCC
check with a negative control at the boundary under test. This also applies to component
checks and isolated VLA action checks.

1. Run TTNN and the upstream reference on the same input `A` with the same weights. Draw
   random weights once and reuse those values throughout the check.
2. Run the reference again with input `B`, changing only the input the boundary should respond
   to. Use a reproducible perturbation, such as another seeded image for a vision tower or
   another conditioning tensor for an isolated projector or action head. Keep all other
   inputs fixed, including starting state and model noise when they are outside the perturbation.
3. Require `PCC(TTNN(A), reference(A))` to meet the stage threshold and
   `PCC(TTNN(A), reference(B))` to fall strictly below the same threshold. Both scores must
   be finite. Also record `PCC(reference(A), reference(B))` to show how much the perturbation
   moved the reference.

Record the inputs or seeds, boundary, threshold and all three scores in the work log. If the
reference outputs remain too similar, choose a perturbation or an intermediate that isolates
the input's contribution, such as the block output minus its residual input. Keep the original
parity comparison and resolve the input control before accepting the stage. The work log holds
the control evidence for stage review, and the runner's parity JSON holds the matched result.

## Stateful sequence

Start both implementations from the specified empty state or initial noise. Feed each
implementation its own previous state at subsequent steps. Record `initial` and `next`
separately. For multiple recurrent steps, use the worst measured value across those steps for
each result according to its acceptance operator, and retain the per-step measurements.
Capture `reset` at a scene boundary or deterministic restart and compare it with the matching
fresh upstream run. Retain a cold-start control with the same input or seed. The BEVFormer
pattern compares recurrent BEV state, class logits and boxes while feeding each side its own
previous BEV. For iterative models, keep the initial noise, schedule and step order matched.

## Composed models

In `composed`, the final TTNN path uses its own TTNN component outputs. Use upstream
conditioning for the isolated VLA action comparison. Record the actual conditioning path
and the action representation in the work log. For iterative action heads, retain the
stepwise comparison with matched initial noise and check the final actions in both cases.

New VLA contracts partition `validation.raw_outputs` into two non-empty
`validation.stage_outputs` arrays, `integration` and `action`. For example, declare
decoder conditioning for integration and trajectory output for action. Each name has its
own acceptance rule and belongs to exactly one array.
