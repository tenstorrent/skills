# Vision evaluation protocol

Define the numerical and semantic checks in `doc/reference/golden_plan.md` before running acceptance tests. Choose the checks that address the model's risks and the user's task. Use `validation.raw_outputs`, `validation.metrics` and `validation.acceptance` for the numerical gates in the model contract. Record each task gate's `data_unit` and `reducer` in its acceptance rule and the split in `validation.dataset`. Use the same result IDs in the plan, implementation and [stage evidence](../../model-bringup/references/stage-evidence.md).

## Numerical parity has two independent axes

**Architecture boundary** locates the compared tensor. Name the operator, layer, block, architectural stage, submodel or end-to-end output, including the exact tensor and layout. Apply the [shared PCC policy](../../model-bringup/references/pcc-acceptance.md) according to what that boundary executes. For example, a layer composed of multiple operations uses the block or module floor.

**Data unit** specifies the elements used to compute a metric once. Depending on the model it can be a channel or token, patch or region, slice or frame, volume or sequence, batch, or the entire split. State which aligned elements are pooled within that unit, how units are identified, and which reducer across units yields the result, such as worst case, median or macro mean. For example, PCC of the logits pooled within each volume and then minimized across volumes differs from the minimum of slice PCCs. Batch size alone does not establish metric granularity. Thresholds for data-level checks depend on the declared model protocol.

In functional stages, compare representative inputs at risk-relevant intermediate boundaries and each declared raw end-to-end output. During task evaluation, measure raw-output parity on the declared real-data units before postprocessing. Report finer-grained diagnostics that can expose outliers hidden by aggregation, such as minimum and median frame PCC and error, plus the worst frame. Apply a hard threshold at a finer grain only when the protocol declares that check as a gate.

## Units with low signal

PCC is undefined for constant tensors and can be sensitive to small absolute errors when the signal varies little. If this matters for a slice, frame or region check, declare the following before acceptance:

1. **Which units carry task signal.** Use task-relevant labels or a fixed rule based on the pinned reference alone. Record the signal measure, threshold, units, and valid mask or region. Use the same aligned elements on both sides. Never use TTNN outputs, observed PCC or test failures to assign units to groups.
2. **Which checks apply to each group.** Apply the declared PCC rule to units where correlation is meaningful. Keep low-signal units under declared absolute-error checks and an output check where applicable, such as foreground false-positive area on empty segmentation slices. Choose metric bounds and reducers for each gated group in advance. An empty group supplies no evidence for a required gate.
3. **What is reported.** Give counts per group, PCC summaries for finite scores, the number of undefined scores, and the worst cases under the relevant error and task checks. A matching constant pair can satisfy an absolute-error check. Its PCC remains undefined. Keep all eligible units in coarser-grained comparisons and dataset task metrics according to their own declared protocols.

A low PCC on a slice with an empty ground-truth mask can be expected when the reference output is nearly flat and the absolute error is small. An empty mask alone does not establish low signal or rule out false-positive predictions. For example, a predeclared U-Net slice check can gate PCC on foreground-bearing slices with sufficient reference variation, account for any degenerate foreground slices with an absolute-error check, and separately check absolute probability error and false-positive foreground on empty slices. All groups still contribute to the declared volume and dataset checks.

## Semantic agreement and task quality

Run the pinned reference and TTNN with identical samples, preprocessing, postprocessing and evaluator semantics. For each relevant metric, specify the pairing.

| Question | Pairing | Examples |
| --- | --- | --- |
| Do the raw outputs agree? | TTNN raw tensor vs upstream raw tensor | PCC with an absolute-error diagnostic |
| Do the task outputs agree? | TTNN postprocessed prediction vs upstream postprocessed prediction | Dice or IoU of segmentation masks, matched detections, trajectory distance |
| How well does the port do on the task? | TTNN prediction vs ground truth | Dataset-defined Dice, mAP, top-1, or a task-specific score |
| How well does the reference do on the task? | Upstream prediction vs the same ground truth | Same evaluator and aggregation as the TTNN score |

With ground truth, report both task scores and their delta. Include direct prediction agreement where it can expose model-visible changes. Gate on the contracted drift limit and any absolute quality floor required by the task or operator. Keep the reference baseline visible. A small delta can occur when both implementations have low absolute quality. Where ground truth is unavailable, record the limit on quality claims and use the contracted available evidence.

For each comparison, record its result ID, pairing, architecture boundary or postprocessed output, data unit, within-unit alignment or masking, reducer and role as gate or diagnostic. For a gate, record the operator, threshold and unit. Pin the split, resolution, sample selection and expected count, case weighting, and the policy for empty masks, constant tensors or undefined scores where relevant. Preserve diagnostic counts and outliers in the report.

## Approval for changes to an existing gate

Choose the protocol before viewing acceptance scores. Apply predeclared rules, fix implementation issues, and investigate failures with additional diagnostics within the authorized run. Retain the failed result. Changing an existing gate's data unit, pairing, mask, signal grouping, reducer, sample selection, resolution or numeric threshold after observing results requires explicit operator approval before the revised protocol can count toward acceptance. Record the reason, approval and both protocols. Recompute from the same paired predictions when they suffice, or rerun the affected checks and bind the evidence to the revised contract. The [evidence checker](../../model-bringup/references/stage-evidence.md#cv-task-protocol) checks the declared scope against the measured scope and binds revisions to the stage 01 baseline. Independent review verifies timing, approval and how the metric was computed. Approval belongs to the operator.

When an existing contract omits a data unit or reducer, establish it before a new acceptance run. For an existing run, preserve the original report and identify the rule actually used. Apply the gate-change process before replacing that rule.

## Example: slice-based U-Net segmentation

A model can run inference on 2D slices while its upstream task protocol scores 3D patient masks. One possible plan, when agreed before acceptance, is:

- **Volume parity.** Compare matched TTNN and PyTorch logits and probabilities at the end-to-end boundary. Compute one PCC per patient volume over all paired raw-output voxels before postprocessing. Gate on the minimum across cases and report slice PCC and error distributions and outliers.
- **Foreground-slice parity.** When per-slice fidelity is a task requirement, add a separate task gate for the minimum probability PCC across slices with ground-truth foreground and sufficient variation in the pinned reference. Record the reference variation measure and cutoff before evaluation. Report coverage, check degenerate foreground slices with absolute error, and check empty slices for absolute error and false-positive foreground. A volume pass supplies no evidence that the foreground-slice gate passed.
- **Prediction agreement.** Report per-patient Dice between the two postprocessed masks, including the worst case. Define the two-empty-mask convention explicitly.
- **Task quality.** Compute patient Dice against the same ground-truth mask separately for TTNN and PyTorch. Report their macro means, the individual case scores and the mean-score delta. Apply any contracted absolute Dice floor to the appropriate implementation at the declared input geometry.

Similar Dice against ground truth can coexist with differences in predicted masks and low raw slice PCC. Report each result with its pairing and unit.
