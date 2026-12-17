---
name: onnx-to-pytorch
description: Convert an ONNX export of a model into a plain, readable PyTorch reference (one torch call per ONNX node, static shapes, no onnx runtime dependency) verified against ONNX Runtime, for use as the golden source of a TTNN port. Use when the model's only upstream form is an ONNX file, or when an ONNX export is the authoritative reference.
---

# ONNX to plain PyTorch

Produce a PyTorch reference from an ONNX graph, prove it matches ONNX Runtime (ORT), and hand it to
the functional-modules stage as the thing TTNN modules are compared against. This skill does not
lower anything to TTNN.

## Prerequisites

1. Inside a model bring-up run, follow [model-bringup startup](../model-bringup/SKILL.md#startup).
   For a standalone conversion (no bring-up run, no contract), skip it; steps 2 and the
   `$stage-review` at the end then apply only if you have a contract or are handing off to a stage.
2. The model contract names the ONNX files, their provenance and the golden source. ORT is an allowed
   reference only when the contract says so; the converted PyTorch is an intermediate that must be
   verified against ORT before anything is compared to it.
3. Treat ONNX files as untrusted input. Run tools with `python -I` and pass paths as arguments.
4. Read [the converter guide](references/converter-guide.md).
5. The tools need `torch`, `onnx`, `onnxruntime` and `onnxsim` in the environment that runs the
   converter and verifier. The generated models need only `torch` (see Verification).

## The converter is a reference, not a black box

The bundled tools in [tools/](tools/) (see [PROVENANCE](tools/PROVENANCE.md)) were written for one
model family and assume things about it (see the assumptions table in the guide). Do not run them from
the installed plugin and do not edit them in place. Work on a copy:

1. Copy `tools/` to `MODEL_DIR/reference/onnx_to_torch/`. All later edits happen there and are
   committed with the model.
2. List every ONNX file with its inputs, outputs, op types and custom domains before changing
   anything.
3. Run `onnx_to_torch.py --scan SRC_ROOT` on the copy. It prepares the graph exactly like a real run,
   then lists every missing op emitter and every unsupported attribute variant at once (op, count,
   example nodes, the attribute and value), plus an op histogram and the custom domains. Exit status 1
   means there are gaps. That list is the gap analysis. Report it before extending. A normal run prints
   the same list before it stops.
4. Extend the copy only for the gaps found, following the rules in the guide. Keep helpers built from
   simple torch ops so they can be lowered later. Unsupported attributes (`auto_pad`, asymmetric pads,
   MaxPool dilation, unknown attributes) fail loudly; do not silence them, implement or reject them.
5. Defaults: onnxsim does shape inference and constant folding, and its optimizer rewrites (BatchNorm
   folding into Conv, MatMul+Add to Gemm, Dropout removal) are OFF, so the output stays close to one
   torch line per ONNX node. `--optimize` turns the rewrites on, `--no-fold` also turns constant
   folding off. There is no silent fallback between modes. Every run writes `departures.txt` next to the
   generated code listing what differs from the delivered graph.
6. Model-specific graph rewrites are opt-in (`--rewrite FILE.py`); none is applied by default. The bundled
   `tools/examples/static_selection_rewrite.py` and the supported-op list are worked examples of the pattern.
   Another model's data-dependent path needs its own rewrite.

```
python -I tools/onnx_to_torch.py --scan SRC_ROOT                    # gap list, no output written
python -I tools/onnx_to_torch.py SRC_ROOT DST_ROOT                  # generate .py + .weights.pt + departures.txt
SEED=1,3 python -I tools/verify.py SRC_ROOT DST_ROOT                # verify against ORT
python -I tools/check_emitters.py SCRATCH_DIR                       # self-test of the emitters (needs a scratch dir)
```

## Input convention

ONNX exports usually leave normalisation (channel order, mean, std, value range) outside the graph,
and nothing in the file says what it was. Verifying the PyTorch against ORT on random or synthetic
inputs proves graph equivalence only. Establish the real convention with ORT on real samples before
handing off: try the plausible candidates, keep the one that gives confident outputs that land on
ground truth, and record the choice and the evidence in the contract. Do not copy the convention from
a sibling PyTorch config without that check.

[The converter guide](references/converter-guide.md#input-convention) lists the fields of the input contract
(channel order, range, resize, canvas and pad, calibration inputs, valid integer ranges, host-side work), the
evidence to run (first-layer statistics, documented vs wrong candidates on real photos, ground truth) and how to
label a convention confirmed or unconfirmed.

## Verification

- Verify every generated model against ORT on the original ONNX with `tools/verify.py`, at least two
  seeds, with maximum relative error below 1e-3 on every output unless the contract sets another bar.
  The report is per input kind (randn, uniform, smooth, zeros, constants) and per output with abs, rel
  and L2 error. Use `--inputs FILE.npz` for real samples and `--input-spec FILE.json` for ids, masks
  and other inputs that need valid ranges.
- The 1e-3 bar is blind to small systematic mistakes (a wrong LayerNorm epsilon of 1e-2 still passed
  at 7.5e-4 in a test). For models where that matters add `--fp64 --gate-fp64`: it compares both ORT
  and the generated model with a float64 evaluation and fails if the generated model is more than 3x
  further from it than ORT is.
- Include an input that exercises each data-dependent path.
- Any static rewrite of dynamic behaviour must be proven exact against the dynamic version on inputs
  that cover its edge cases, and recorded as a departure from the graph.
- On mismatch, compare intermediate tensors node by node (`--taps NAMES` or `--taps-auto N`) and find
  the cause before changing a tolerance. The ONNX export itself can be wrong; prove which side is right with an independent
  reference, and record export bugs instead of "fixing" the PyTorch toward ORT.
- Confirm the generated models import and run without onnx, onnxruntime or onnxsim installed
  (`tools/torch_only_check.py`: `save` stores ORT outputs from an environment that has onnxruntime,
  `run` re-checks them from an environment that has only torch).

## Evidence

Write under `MODEL_DIR/doc/reference/`: the generator log, the verification log (per model, per seed),
an op inventory, every departure from the graph (start from the generated `departures.txt`), and the
failure list from the first run (the `--scan` output). Keep weights
and large tensors out of Git. Run `$stage-review` before handing off.

## Handoff

The verified PyTorch is the reference for module-level goldens in `$functional-vision`. Record whether
a TTNN module should follow the node-level code or a restructured module layer, and keep any restructured
layer verified against the converter output.
