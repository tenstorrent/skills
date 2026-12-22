# PCC acceptance policy

Use the boundary being validated to choose the default minimum PCC:

| Boundary | Default minimum PCC |
| --- | ---: |
| One operator against its reference semantics | `0.999` |
| A block, layer, module, or other composed intermediate | `0.99` |
| The complete end-to-end model raw output | `0.95` |

Classify the comparison by the implementation boundary under test, not by the number of tensor
operations used to compute the metric. A full decoder layer is a block even when a test exposes
only one output tensor. A final model output is end-to-end only when the measured path includes
the complete contracted model, including its own TTNN intermediates and state. Component outputs
inside a composed model remain block boundaries until the complete composition is measured.

These values are defaults, not targets to weaken stricter model- or stage-specific requirements.
Keep a stricter threshold when the model contract, an established regression test, or the active
stage requires one. Record the selected boundary, threshold, measured PCC, shapes, dtypes, inputs,
weights, and reference implementation in the test evidence. Random-weight or random-input checks
also require the [input-control check](stage-evidence.md#input-control-check).

## Thresholds below the default

Do not accept a lower PCC threshold based only on synthetic inputs, random weights, qualitative
inspection, or an explanation that reduced precision is expected. A threshold below the applicable
default is allowed only when a real task-accuracy evaluation:

1. runs the TTNN model and the authoritative pinned reference on the same real dataset split or
   explicitly authorised fixed subset, in the same sample order and with identical preprocessing,
   postprocessing, and metric semantics;
2. records the dataset and split, sample selection, sample count, reference score, TTNN score, delta,
   and the raw-output PCC that motivated the exception;
3. passes the task-metric acceptance rule declared in the model contract; and
4. records the lower PCC rule and its real-accuracy justification in the model contract and work log
   before stage acceptance.

The task metric decides whether the lower raw-output correlation is acceptable; it does not turn the
lower PCC into numerical equivalence. Stage review must reject an exception with missing, stale, or
failing real-accuracy evidence. When a trustworthy real task metric is unavailable, retain the
applicable default PCC floor and leave the stage incomplete.
