# Vision validation gates

## Required assets

If a required source, checkpoint or dataset is absent, check existing copies, authoritative
access terms, download size and storage. Download obtainable assets into ignored artifacts;
verify and record provenance. Record the exact access failure when retrieval fails. Never commit
downloaded assets or silently shrink the contracted metric.

## Reference runtime

Goldens and reference metrics come from running the pinned upstream code with the pinned weights.
If its runtime does not install in the target venv, run it in an isolated environment (venv,
conda or container) pinned to upstream's dependency versions. For a missing native or CUDA
extension, use the framework's own PyTorch fallback when one exists, and record each substitution.

A transcription (rewritten upstream forward code) is a last resort, allowed only after both
attempts fail. Then:

- Record the exact runtime failure as a contract risk and in `doc/reference/source_manifest.json`.
- Run upstream code on the same inputs and compare the transcription against it: the whole model
  where upstream runs, otherwise every module from preprocessing through postprocessing.
  Checking a subset of modules leaves the rest unverified.
- Execute upstream postprocessing code; auditing its formulas is not a comparison.
- Give every substituted operator its own control against upstream semantics.
- Label the reference `transcribed` in parity and task-evaluation artifacts. Never report
  agreement with it as upstream parity.

## Input preprocessing provenance

A port and its reference can agree perfectly on inputs that the released weights were never
trained on. Comparing both sides on the same assumed inputs cannot detect a wrong assumption, so
establish the convention independently before building any golden:

1. Search the upstream repository's documentation (README, `docs/`, issues linked from them) for a
   note on preprocessing for the released checkpoint. Configs drift from checkpoints: a later
   config edit may not match the weights that were published. When docs and config disagree, treat
   it as an open question and test it, do not pick the config by default.
2. Inspect the checkpoint for the input scale it expects, for example the first normalisation layer
   (`bn1.running_var` near 1e4 implies 0-255 caffe-style input; near 1 implies standardised input)
   and the first convolution's weight scale.
3. Run the unmodified reference on a few real dataset samples under each candidate convention
   (channel order, mean/std, 0-1 vs 0-255, resize/pad) and compare against ground truth. The
   candidate that gives confident, plausible outputs is the convention; a reference that is
   near-blind (low scores, outputs at chance) means the convention is wrong.
4. Record the chosen convention in `validation.preprocessing` of the model contract (channel
   order, mean, std, value range, resize/pad) with the evidence for it: doc location, checkpoint
   statistic and the real-sample check. Generate synthetic goldens only after this is done, and
   make the same constants the default of the port's host preprocessing.
5. For an ONNX source, the graph usually has no normalisation nodes and no documentation of the
   input convention. Treat it exactly the same way: infer it from real data with ONNX Runtime and
   record the evidence. ORT and the converted PyTorch only prove graph equivalence, not input
   semantics.

### Published results and target preprocessing

When using a published score, find the upstream evaluation code, config or instructions associated
with that score. Record the checkpoint, split, input geometry and transforms, postprocessing, and
metric aggregation. Capture relevant resize, crop and pad settings, interpolation, input range,
channel order and normalization. Mark any setting that cannot be verified.

Record the target convention in `validation.preprocessing`. In `doc/reference/golden_plan.md`, note
any differences between that convention and the published protocol and which protocol each score
or absolute quality gate uses. For a relevant published score, define what constitutes a material
shortfall before measuring acceptance. Use the documented metric, units and expected variation
for the task. Evaluate the port and pinned reference under the same target protocol.

If the target reference has a material shortfall, stage 05 requires a pinned upstream control
under the published protocol, a verified equivalent run, or a documented reason reproduction is
blocked. Record the observed gap and its disposition. When using a blocked disposition, identify
the missing dependency or evidence and the quality claims it limits. Stage review checks that
disposition before closure. Resolve reproducible shortfalls under the published protocol or record
the unresolved cause and limit claims to the verified protocol. Apply each absolute gate to the
protocol it specifies.

For example, a U-Net whose published Dice used `256 × 256` can have `480 × 640` as its contracted
input. To investigate a Dice shortfall, run upstream at both settings on the same cases, keeping
other settings fixed where possible. Compare TTNN with upstream at `480 × 640` and label the
`256 × 256` reference score separately. Apply the task-evaluation preflight below if needed.

## Real-data check

Use the predeclared [evaluation protocol](evaluation-protocol.md) for the raw-output gate's data
unit and reducer, the task comparisons, and the separate diagnostic results.

Synthetic-input parity cannot show that a port is correct on the task, and a task that depends on
convention (see above) can hide a systematic error. Before the final review run the port and the
reference on the contract's real dataset samples (or an authorised subset, with the licence terms
recorded) in the same order, including the first frame and later frames for stateful models.
Report, per raw output, minimum and median finite PCC and error over frames or equivalent units,
the worst cases and any declared signal groups, task-level agreement (for example matched
detections, trajectory L2) and the task metric of both reference and port against ground truth.
A reference that scores near chance on the real samples invalidates the
run: fix the input convention first. A cold-cache first run and a warm run must agree; keep input
files and reference outputs fixed while a run is in progress.

This real-data check is also the only basis for accepting a PCC threshold below the boundary default
in the [shared PCC policy](../../model-bringup/references/pcc-acceptance.md). The task metric must pass
its declared contract rule; merely running real samples does not justify the exception.

## Top-k selection

Run selectors independently, retain upstream indices and align downstream tensors by shared
index before PCC; never feed reference indices into TTNN acceptance runs. Report both selected
counts, shared and unmatched counts. Record the reference score gap between ranks k and k+1, and
each unmatched candidate's reference-score distance from the rank-k score. Every unmatched
candidate must lie within the measured upstream score error of that boundary; one outside it is a
selector or upstream defect, not precision noise. Do not raise model precision only to make
selections identical; boundary swaps within score error are expected and are judged by the task
metric. Aligned PCC alone is insufficient: run the task metric and check rank order when the
declared output requires it.

## Task evaluation

- Estimate remaining total time across configurations and reference/device passes from a bounded
  pilot or warmed timings, including startup, completed samples and uncertainty.
- If it exceeds one hour, warn the user before the long run. Offer the full contracted check and
  feasible faster choices with an ETA and acceptance consequence for each. A fixed subset gives
  an early signal, not a full-dataset pass; final use requires an explicit contract, protocol and
  threshold revision plus review. Record the estimate and choices in the stage work log and, when
  enabled, its telemetry packet before waiting for a reply.
- Reuse predictions or a faster path only after verifying identical samples and metric semantics.
  Do not promise savings from an unverified path or a pilot followed by the full run.
- A pinned dataset or general bringup authorization is not an informed choice about a newly
  estimated long run. Proceed without asking again only when the user already chose after seeing
  a comparable ETA and tradeoffs. Without a runner reply path, report the pending decision, end
  the turn and leave the goal incomplete; do not start the long check. On an authorized resume,
  preserve work and update the ETA.
