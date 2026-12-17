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
threshold from the contract. Keep detailed commands, samples and per-step evidence in the work log.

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
