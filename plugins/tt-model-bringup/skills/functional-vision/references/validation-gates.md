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
