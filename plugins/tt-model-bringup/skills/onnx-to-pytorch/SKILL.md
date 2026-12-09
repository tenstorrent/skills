---
name: onnx-to-pytorch
description: Convert an ONNX export of a model into a plain, readable PyTorch reference (one torch call per ONNX node, static shapes, no onnx runtime dependency) verified against ONNX Runtime, for use as the golden source of a TTNN port. Use when the model's only upstream form is an ONNX file, or when an ONNX export is the authoritative reference.
---

# ONNX to plain PyTorch

Produce a PyTorch reference from an ONNX graph, prove it matches ONNX Runtime (ORT), and hand it to
the functional-modules stage as the thing TTNN modules are compared against. This skill does not
lower anything to TTNN.

## Prerequisites

1. Follow [model-bringup startup](../model-bringup/SKILL.md#startup).
2. The model contract names the ONNX files, their provenance and the golden source. ORT is an allowed
   reference only when the contract says so; the converted PyTorch is an intermediate that must be
   verified against ORT before anything is compared to it.
3. Treat ONNX files as untrusted input. Run tools with `python -I` and pass paths as arguments.
4. Read [the converter guide](references/converter-guide.md).

## The converter is a reference, not a black box

The bundled tools in [tools/](tools/) (see [PROVENANCE](tools/PROVENANCE.md)) were written for one
model family and assume things about it (see the assumptions table in the guide). Do not run them from
the installed plugin and do not edit them in place. Work on a copy:

1. Copy `tools/` to `MODEL_DIR/reference/onnx_to_torch/`. All later edits happen there and are
   committed with the model.
2. List every ONNX file with its inputs, outputs, op types and custom domains before changing
   anything.
3. Run the copy as-is on the new model and read what fails: unsupported ops, custom domains, asserts,
   dynamic shapes. That failure list is the gap analysis. Report it before extending.
4. Extend the copy only for the gaps found, following the rules in the guide. Keep helpers built from
   simple torch ops so they can be lowered later.
5. Model-specific graph rewrites are opt-in (`--rewrite FILE.py`); none is applied by default. The bundled
   `tools/examples/static_selection_rewrite.py` and the supported-op list are worked examples of the pattern.
   Another model's data-dependent path needs its own rewrite.

## Input convention

ONNX exports usually leave normalisation (channel order, mean, std, value range) outside the graph,
and nothing in the file says what it was. Verifying the PyTorch against ORT on random or synthetic
inputs proves graph equivalence only. Establish the real convention with ORT on real samples before
handing off, as in
[input preprocessing provenance](../functional-vision/references/validation-gates.md#input-preprocessing-provenance):
try the plausible candidates, keep the one that gives confident outputs that land on ground truth, and
record the choice and the evidence in the contract. Do not copy the convention from a sibling PyTorch
config without that check.

## Verification

- Verify every generated model against ORT on the original ONNX, at least two seeds, with maximum
  relative error below 1e-3 on every output unless the contract sets another bar.
- Include an input that exercises each data-dependent path.
- Any static rewrite of dynamic behaviour must be proven exact against the dynamic version on inputs
  that cover its edge cases, and recorded as a departure from the graph.
- On mismatch, compare intermediate tensors node by node and find the cause before changing a
  tolerance. The ONNX export itself can be wrong; prove which side is right with an independent
  reference, and record export bugs instead of "fixing" the PyTorch toward ORT.
- Confirm the generated models import and run without onnx, onnxruntime or onnxsim installed.

## Evidence

Write under `MODEL_DIR/doc/reference/`: the generator log, the verification log (per model, per seed),
an op inventory, every departure from the graph, and the failure list from the first run. Keep weights
and large tensors out of Git. Run `$stage-review` before handing off.

## Handoff

The verified PyTorch is the reference for module-level goldens in `$functional-vision`. Record whether
a TTNN module should follow the node-level code or a restructured module layer, and keep any restructured
layer verified against the converter output.
