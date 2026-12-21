---
name: accuracy
description: "Measures a TT port against an fp32 CPU reference: per-layer goldens to build each fused layer against, KL (mean, p95) and top-1 per position bucket at short and long positions on the served path, agentic text scored on model-written tokens; sets the bounds, what counts as a defect, and which accuracy-for-speed changes may stay on. Use when building the fp32 reference, when building or changing a fused layer, choosing precision, when long-context output drifts, and before evals."
---

# Accuracy

## Reference
- fp32: the checkpoint's weights upcast, HF on CPU, layer-streamed if it does not fit in RAM. It is the only
  reference. Run the computation the checkpoint's config specifies: HF's CPU fallback path can differ from it.
- Per-layer goldens, saved once on short texts: each layer's input and output and the logits. Each fused layer is
  built and tested against its layer's goldens; a test that passes on PCC alone can hide a small uniform error
  (ttnn-traps), so also compare the logits (KL, top-1).

## What to measure
- Teacher-forced on fixed texts of the kinds the evals produce (reasoning, code, agentic chat), TT against fp32,
  per position bucket: KL divergence of the next-token distributions (mean and p95) and top-1 agreement.
- Short context (a few hundred to a few thousand positions) and long: chunked prefill to `accuracy_long` in
  run_spec.json, as served, then a few hundred teacher-forced decode steps at that position. Then the longest decode
  context whose CPU reference fits the budget (estimate it from the time the first long reference takes); if none
  does, say why in REPORT.md.
- The served path, not only the module: prefill through the vLLM adapter, decode, and a long conversation built the
  way the server builds it (session reuse) compared with one cold prefill.
- Agentic text: score the tokens the model writes plus user and system tokens. Tool-output tokens are unpredictable
  even for fp32 (~49% top-1) and would loosen the bounds until they hide regressions.

## Bounds
- Set them from your most precise short-context TT-vs-fp32 configuration that fits the product (run_spec.json) on
  the device; if weights, KV or tables must be compressed to fit, the bounds include what that compression costs,
  checked up to `accuracy_long`, not only short. For reference, ports whose weights fit uncompressed measured KL
  p95 ~0.01–0.03 and top-1 97–99% on short reasoning text.
- Long positions: within a point or two of short-context top-1 and a similar KL. A good port's error grows little
  with context.
- Outside the bounds is a defect to fix, not a property of the model.

## Changes
- A bit-identical change needs only a check that outputs are identical.
- A change that trades accuracy for speed: measure it here at short and long positions and with served-check, record
  the deltas next to the speed gain.

## Comparing eval failures with fp32
Only after an anomaly (garbled text, loops, a gap to the card in a matched setup), on a few failures plus controls.
It is slow (CPU hours per long trajectory). If TT matches fp32 on the failures, they are the model's own; a gap to
the card then lies in the eval setup or the serving path.
