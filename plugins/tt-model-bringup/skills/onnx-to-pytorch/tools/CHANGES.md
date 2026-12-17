# CHANGES versus the plugin snapshot

Working copy of `plugins/tt-model-bringup/skills/onnx-to-pytorch/` (the plugin itself was not edited). Everything below is flow tooling only:
no TTNN, no hardware. Evidence is in `doc/VALIDATION.md` and `doc/logs/`.

## sha256 of the ORIGINAL plugin files

```
a38083e8024a531df28a3e09e7847a0b4adc3fe1938080995f9643549db33510  SKILL.md                                  (unchanged)
29ce6777f1a828ca4d8d163e886575559da2d60971544e955f554c7f119b5c14  references/converter-guide.md             (edited, see below)
7c901d6514fa65c96caa2daa32760d71ced661a174582059ac26ee58487c6d64  tools/PROVENANCE.md                       (edited)
33c3678cd2a5ebc0978ff9693bf6c5486d3959b462730d0e97f7027a1fad84d1  tools/onnx_to_torch.py                    (rewritten)
c7bcd3d5280a3ed9ade23762df6f6f4e325123c04e3e10d39069b9bf47e9e511  tools/onnx_ops.py                         (extended)
ab89ec2ca4988dad08f265f90368c64ea05a15752734c79102f28f5ced5f5e10  tools/verify.py                           (rewritten, same CLI)
ef370d7986db845adafff0a3f40463d6456103627b89a8bd9c438e14de2e8980  tools/compare_variants.py                 (unchanged)
008602d2339f84f6ba2a8c30b06f8a6f564f3db150e4422dd568bf8e12dd5fce  tools/examples/static_selection_rewrite.py (unchanged)
4471c8f8c81248a332598b91f27c394e0043b590120ff13b5c2ba38922e3c01b  agents/openai.yaml                        (unchanged)
```

sha256 of the NEW or CHANGED files in this working copy:

```
8d13bef6fd4296e72778888ff37bb4da56c3e14146bfdc59bfb7683e68a90c5f  references/converter-guide.md
89dbd03cee5a6e0f09381c1544f2992c9e3140a13bdc6f20384823673097b85c  tools/broken_model_demo.py
3f2e2f6b27d67f943c15d19a0becf365a0a8755f4840c0c3f53b84fdf23d0aaa  tools/check_emitters.py
ef370d7986db845adafff0a3f40463d6456103627b89a8bd9c438e14de2e8980  tools/compare_variants.py
caca7bd23cda372f2ca5c365ceaf520e456c8a1bc8b04fcee13a7b37c1756458  tools/onnx_ops.py
d449221b628b02038759747bf6bbf08be6240260efd636a42833586c5e1f7d19  tools/onnx_to_torch.py
b5e7012ea6c2dc02a29f206223b6c04b7920183270c956ffa48e17160946195b  tools/scan_hazards.py
459007df798ff10ddb047c7303cdda15de274218e7c64424b7d49710af9da86d  tools/torch_erf_first_call_probe.py
e6f57faeb0817f4d2d970e594817eb10975f3e135837f5d89c74a3ae64c73846  tools/torch_only_check.py
a9d30bceff6db9e4a7075c17963da9f3a120811227acf8853219f96c6e3159aa  tools/validate_models.py
d14730f250e68e9706afc528144bfe09b7b25023a7dc200ea52f3cdc98dd47c3  tools/verify.py
b8835341896a80062eeb0bbd4c4ee6e203ceb69a6d0b3cf2d41a01e502f2ecfc  tools/PROVENANCE.md
4d0c2232d168b153d6943576b8dfa24f80bfa5514c8a25cd206818ba7a8ded2e  doc/VALIDATION.md
```

## diff -ru summary (plugin snapshot vs this copy, excluding doc/ and CHANGES.md)

```
SKILL.md                                         identical
agents/openai.yaml                               identical
references/converter-guide.md                    changed  +60 -9
tools/PROVENANCE.md                              changed  +20 -2
tools/broken_model_demo.py                       NEW      +65
tools/check_emitters.py                          NEW      +1316
tools/compare_variants.py                        identical
tools/examples/static_selection_rewrite.py       identical
tools/onnx_ops.py                                changed  +66 -3
tools/onnx_to_torch.py                           changed  +827 -80
tools/scan_hazards.py                            NEW      +88
tools/torch_erf_first_call_probe.py              NEW      +14
tools/torch_only_check.py                        NEW      +73
tools/validate_models.py                         NEW      +172
tools/verify.py                                  changed  +412 -33
(full `diff -ru` of the plugin snapshot against this copy: doc/logs/diff_snapshot_vs_v2.txt)
```

## A. `--scan`
`onnx_to_torch.py --scan ONNX_DIR [rel.onnx ...]` loads and prepares the graph, walks ALL nodes (a failing node poisons its outputs with
placeholders so later nodes are still examined) and prints every missing emitter and every unsupported attribute variant (op, count, example
node names, attribute, value), an op histogram and the custom domains. Exit 1 if anything is missing. A normal run prints the same full list
before it stops with `ConversionError`.

## B. Emitters (each with ORT one-node cases in `tools/check_emitters.py`)
LayerNormalization (`F.layer_norm`, axis/epsilon/optional bias), InstanceNormalization (`F.group_norm`, `F.instance_norm` crashes on spatial
size 1), Erf, Gelu (`none`/`tanh`), Sin, Cos, Resize nearest + linear (ORT float32 index maths via `onnx_ops.resize_linear`; cubic and
antialias=1 rejected), ConvTranspose 1/2/3-D, BatchNormalization (inference only), Dropout (identity; mask output and training mode rejected),
Pad (constant, reflect, edge, negative pads in constant mode, pads as input, opset-18 `axes`; wrap rejected), TopK (stable sort so ties keep
the lower index like ORT; `sorted=0` rejected), Conv and MaxPool for 1-D and 3-D as well as 2-D. Not exact or not testable, therefore still
missing: AveragePool, Neg, Abs, Tanh, cubic Resize (see doc/VALIDATION.md).
`check_emitters.py` merges all earlier per-model harnesses (every earlier case kept; identical duplicate generic cases from different
harnesses are merged by name) and has negative controls (`--neg-control NAME|all`).

## C. Loud failures
Each names node, op, attribute and value (see the "Loud failures" list in the converter guide): auto_pad, asymmetric pads, MaxPool dilations,
Reshape allowzero=1 with a literal 0 (allowzero=1 without a 0 is logged as harmless), Reduce* noop_with_empty_axes=1, Gemm
transA/alpha/beta/non-1-D bias, a generic unknown-attribute guard (an `ATTRS` table of every attribute each op understands, with the default
at which an ignorable attribute may be ignored), custom domains. Transpose without `perm` now reverses the axes. Split with `num_outputs`
uses ceil chunks with a smaller last chunk (the old code emitted equal chunks and was wrong for uneven dims). `verify.py` handles bool, uint8,
int8, int16, int32 and float16 graph inputs.

## D. Default optimizer OFF
`perform_optimization=False` at every onnxsim call (initial, fallback, refold); shape inference and constant folding stay ON.
`--optimize` restores the old behaviour, `--no-fold` skips constant folding, `--rewrite FILE.py` re-simplifies with the same flags.
There is no silent fallback: if the default mode stops on a missing op the error says so and points to `--scan` and `--optimize`; a crash of
the optimizer in `--optimize` mode is retried with the optimizer OFF and a WARNING is printed. `weights.pt` keys equal the ONNX initializer
names; the generated file's docstring and `DERIVED_WEIGHTS` list exactly which tensors are derived (Gemm `.T` copy, `.idx` tables, folded
constants). A WARNING is printed when the exported opset is below 16 (the opset label is raised without converting the graph).

## E. `departures.txt`
Written next to the generated model and printed: flags, op histogram before/after, node counts, folded and new constants, initializers no
longer present under their name, anonymous-name counts (regex from the earlier optimizer comparison), derived weight tensors.

## F. Kept
GridSample bilinear+zeros helper (`onnx_ops.grid_sample`), `--rewrite`, `fuse_layernorm` (now also with ReduceMean axes as input; no double
handling with native LayerNormalization; tested), `compare_variants.py` (unchanged). `--no-optimize` is accepted as a no-op with a note.

## Verifier (`tools/verify.py`, added scope)
Same CLI (`SEED=<n> verify.py ONNX_DIR OUT_DIR`), same final OK/MISMATCH/FAIL line and the same pass bar (max relative error < 1e-3 per
output, max-norm normalised, floor 1e-6). New: per-OUTPUT abs, max-norm rel, elementwise-floor rel, L2 rel and max|ref|; one untimed
warm-up with a cold-vs-warm report; input kinds randn, uniform, smooth, zeros, const_pos, const_neg, extreme (diagnostic, not gated), `--inputs
DIR.npz`, `--input-spec`, bool/int defaults; coverage (distinct argmax per row/class channel, weak-test flag, near-threshold fraction);
`--fp64` (+ `--gate-fp64`); `--taps` / `--taps-auto N`; `WARMUP=0` and `--quiet`. The seed-independent kinds (zeros, const_pos, const_neg)
run once. `load_module` and `make_inputs` remain importable (used by `compare_variants.py`).

## Other files
`tools/onnx_ops.py`: `onnx_reshape(..., allowzero)`, `resize_linear`. New tools: `check_emitters.py`, `scan_hazards.py`, `validate_models.py`
(the driver used for doc/VALIDATION.md), `torch_only_check.py`, `broken_model_demo.py`, `torch_erf_first_call_probe.py`.
`references/converter-guide.md`: commands and flags, op coverage, op variants, optimizer row, graph passes, loud-failure list, verification
section. `tools/PROVENANCE.md`: what was added and how it was tested. SKILL.md, agents/openai.yaml, compare_variants.py and the example
rewrite are byte-identical to the snapshot.

## Behaviour differences a user will notice
- Default graphs have MORE nodes (BatchNorm, Pad, Dropout, Conv+BN stay as nodes) but weights are the delivered initializers, byte for byte.
- A graph with an op that has no emitter now fails with the complete list rather than the first op; use `--scan` first.
- `--optimize` output can differ from the default output in node count and weight names, not in values (see doc/VALIDATION.md).
