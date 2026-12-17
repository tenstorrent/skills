# Converter guide

Adapted from a worked conversion of one model (see [PROVENANCE](../tools/PROVENANCE.md)). Versions below
are what that run used; resolve current ones for a new model and record them.

## Environment

The converter needs `onnx`, `onnxsim`, `onnxruntime`, `numpy` and `torch` (to verify). Generated models need
only `torch`. Use a fresh venv, for example:

```
python3 -m venv <SCRATCH>/venv_o2t
<SCRATCH>/venv_o2t/bin/pip install torch --index-url https://download.pytorch.org/whl/cpu
<SCRATCH>/venv_o2t/bin/pip install onnx onnxsim onnxruntime numpy
```

## Commands (run on your copy under `MODEL_DIR/reference/onnx_to_torch/`)

```
T=MODEL_DIR/reference/onnx_to_torch
PY=<SCRATCH>/venv_o2t/bin/python
# 1. list EVERY gap first (no files written; exit status 1 if anything is missing or unsupported)
$PY -I $T/onnx_to_torch.py --scan <ONNX_DIR> [rel/path.onnx ...]
# 2. generate (default: onnxsim optimizer OFF, constant folding ON); writes <OUT_DIR>/<model>.py, .weights.pt and departures.txt
$PY -I $T/onnx_to_torch.py [--optimize] [--no-fold] [--rewrite REWRITE.py ...] <ONNX_DIR> <OUT_DIR> [rel/path.onnx ...] | tee <OUT_DIR>/generate_log.txt
cp $T/onnx_ops.py <OUT_DIR>/
# 3. verify against ONNX Runtime (stock use unchanged: same CLI, same final OK/MISMATCH line, same 1e-3 bar per output)
for s in 1 3; do SEED=$s $PY -I $T/verify.py <ONNX_DIR> <OUT_DIR>; done | tee <OUT_DIR>/verification_log.txt
```

Flags of `onnx_to_torch.py`:

| Flag | Effect |
|---|---|
| `--scan` | no generation: prints all missing emitters and all unsupported attribute variants (op, count, example node names, attribute and value), an op histogram and custom domains; exit 1 if any gap |
| (default) | onnxsim graph rewrites OFF (`perform_optimization=False`), constant folding and shape inference ON. `weights.pt` keys equal the ONNX initializer names; the few derived tensors (Gemm `.T` copy, `.idx` tables, folded constants) are listed in the generated file's docstring and in `departures.txt` |
| `--optimize` | the previous behaviour (onnxsim optimizer ON: fuses Conv+BN, folds Pad into Conv, removes Dropout, may rename or merge initializers). Use it only when the default stops on an op that has no emitter and you cannot add one |
| `--no-fold` | also skip onnxsim constant folding (graph stays as exported; more nodes, more `Constant`/`Shape` chains) |
| `--rewrite FILE.py` | model-specific graph rewrite, followed by a re-simplify that respects the flags above |

A normal run also prints the full gap list before it stops; a failure in the default mode that is caused by a missing op says so and
suggests `--scan` and `--optimize`. There is no silent fallback to the optimizer. `departures.txt` (also printed) records op histograms and
node counts before and after, folded and new constants, initializers no longer present under their name, anonymous-name counts, the derived
weight tensors and the active flags.

`verify.py` is described under "Verification" below. `GRID_SAMPLE_IMPL=torch` uses `F.grid_sample` instead of the decomposition.
Pass criterion: every model `OK` (max relative error < 1e-3 on every output).

## What the converter assumes

| Area | Assumption in the snapshot | If your model differs |
|---|---|---|
| Shapes | static; onnxsim must infer them | pin dynamic input dims before conversion |
| Custom ops | only `com.microsoft` GridSample is remapped; any other custom domain is reported (also by `--scan`) and stops the run | map to a standard op in `prepare` or write a helper and an emitter |
| Data-dependent selection | none handled by default; ops such as NonZero/GatherND are emitted as dynamic helpers. A model-specific rewrite is passed with `--rewrite` (example: `examples/static_selection_rewrite.py`, which assumes a NonZero -> Transpose -> GatherND chain and a single Range) | write a rewrite for your pattern, prove it exact against the dynamic version, document it |
| Op coverage | Add And ArgMin BatchNormalization (inference) Cast Clip Concat ConstantOfShape Conv (1-3 D) ConvTranspose (1-3 D) Cos Div Dropout (identity) Equal Erf Expand Flatten Gather GatherND Gelu Gemm Greater GreaterOrEqual GridSample Identity InstanceNormalization LayerNormalization (and decomposed LayerNorm fused by `fuse_layernorm`) Less LessOrEqual Log MatMul Max MaxPool (1-3 D) Mul NonZero Not Pad (constant, reflect, edge) Pow Range ReduceMax ReduceMean ReduceMin ReduceSum Relu Reshape Resize (nearest, linear) ScatterND Shape Sigmoid Sin Slice Softmax Split Sqrt Squeeze Sub Tile TopK Transpose Unsqueeze Where | anything else (for example AveragePool, Neg, Abs, Tanh, cubic Resize, recurrent ops) is listed by `--scan` and raises `ConversionError`; add `op_<Type>` |
| Op variants | Conv/MaxPool: explicit symmetric pads only (no auto_pad), MaxPool dilations 1 and no Indices output; ConvTranspose: auto_pad/output_padding/output_shape handled, dilations and groups as torch; Gemm alpha=beta=1, no transA, transB 0 or 1, 1-D bias; Slice static with positive step; ArgMin without select_last_index; GridSample bilinear + zeros; GatherND batch_dims=0; Resize nearest/linear without antialias; TopK sorted=1 with a constant K; Pad mode constant/reflect/edge with constant pads; Reshape allowzero=1 only without a literal 0 | the unsupported variant is named in the error (node, op, attribute, value); extend the emitter or rewrite the node |
| Optimizer | OFF by default, so BatchNormalization, Pad and Dropout stay as their own nodes and weights keep the ONNX initializer names | `--optimize` restores the old rewrites (weights may then be renamed or merged); read `departures.txt` |
| Helpers | generated code imports `onnx_ops` (`nonzero`, decomposed `grid_sample`) | keep helpers built from simple torch ops |
| Verification | `verify.py` builds feeds from the graph inputs (several input kinds, bool/int defaults, `--inputs`/`--input-spec` for real data) and reports every output separately | add inputs that reach every data-dependent path; use `--inputs` for real data |

## Graph passes

1. `prepare`: remap GridSample, raise the opset label to 16 (a WARNING is printed when the exported opset was lower: the graph is not
   converted), onnxsim shape inference and constant folding with `perform_optimization=False` (`--optimize`: optimizer ON; `--no-fold`:
   no folding). There is no silent retry: if the default mode fails because an op has no emitter, the error says so.
2. Optional model-specific rewrites given with `--rewrite`, each followed by re-simplification (none by
   default; see `examples/`).
3. `remove_dead_nodes`, then `fuse_layernorm`.
4. Emission, one `op_<OpType>` method per ONNX op. Gemm/MatMul weights become `F.linear` with weights stored
   `[out, in]`. Constant-index ScatterND becomes slicing plus `torch.cat`. GridSample becomes a decomposed
   helper. Constants are buffers, never Python scalars inside tensors.

## Loud failures

Each is raised with node name, op, attribute and value, and is also listed by `--scan`: Conv and MaxPool `auto_pad` other than
NOTSET and asymmetric pads; MaxPool dilations other than 1, an Indices output and `storage_order` 1; Gemm `transA`, `alpha`/`beta` other
than 1 and a non-1-D bias; Reshape `allowzero=1` with a literal 0 in the shape (with no 0 it is identical and is only counted in
`departures.txt`); Reduce* `noop_with_empty_axes=1` with empty axes; Resize cubic, antialias=1, a roi input, `axes`, `exclude_outside=1`, non-stretch `keep_aspect_ratio_policy` and unsupported coordinate modes; TopK
`sorted=0`; Pad wrap mode, reflect with negative pads and pads computed at run time; Dropout mask output or training mode;
BatchNormalization training mode; Cast `saturate=0`; any attribute an emitter does not know (generic guard); custom-domain ops. Transpose
without `perm` reverses the axes; Split with `num_outputs` uses ceil-sized chunks with a smaller last chunk, as ONNX specifies.

## Extending an emitter

Match ONNX semantics exactly. Known traps: Flatten is always 2-D; Reshape 0 copies the input dim; a
single-output Split must return a tensor, not a tuple; NonZero is `[rank, N]`; Concat skips empty inputs as
ORT does.

## Verification

`verify.py ONNX_ROOT PY_ROOT [rel.onnx ...] [flags]` (env `SEED`, comma list allowed). Stock use prints one final line per model
(`OK ... max_rel_err=...` or `MISMATCH ...`) and exits 1 if any model is not OK. Before that line it prints, per input kind and seed and per
OUTPUT: max|ref|, abs error, max-norm relative error (the gated number: max|torch-ORT| / max|ORT|, floor 1e-6), L2 relative error, an
elementwise relative error with a floor of 1e-3*max|ref| (max and p99.9), and a coverage line (distinct argmax values, top-1/top-5
agreement, near-threshold fraction; a degenerate argmax is flagged as a weak test).

- One untimed warm-up forward runs first and the log says whether the cold (first) call differs from the warm one. On the validation host the
  first `torch.erf` call of a process intermittently deviated from fp64 by ~2e-4 while ORT's Erf did not (`tools/torch_erf_first_call_probe.py`),
  so a cold-call difference is a torch effect to record, not a converter bug.
- `--kinds randn,uniform,smooth,zeros,const_pos,const_neg,extreme` (default: all; `extreme` is diagnostic and not gated), `--inputs DIR.npz`
  for real inputs, `--input-spec F.json` per-input overrides, `--tol`.
- `--fp64`: also evaluate the generated model in float64 (hard-coded float32/16 lines of `forward()` are listed and patched in a temp copy)
  and report ORT-vs-fp64 and torch-vs-fp64 per output with a `>3x noisier` flag. Use it to decide who is wrong when a gap is above the noise
  floor, for example a LayerNorm/InstanceNorm model with a large mean/std. Diagnostic unless `--gate-fp64`.
- `--taps a,b` / `--taps-auto N`: compare intermediate ONNX node outputs with the generated variables of the same name; reports found,
  renamed and gone (folded away).
- Real-data checks of the end result (decode, top-1) belong in the model README; they are not part of `verify.py`. How to choose and prove the input convention is under "Input convention" below.

## Input convention

An ONNX file defines a function of its input tensor. It does not say what that tensor should contain: channel order,
mean and std, 0-1 or 0-255, resize rule, padding, fixed canvas, or which values mean "no data". Nearly all vision exports
leave this outside the graph. ORT and the converted PyTorch agree on any input, so `verify.py` on random or synthetic
feeds proves graph equivalence and nothing about meaning. A TTNN port compared against the PyTorch inherits whatever
convention was assumed. This section is how to establish and record it.

### What to write down (the input contract)

One entry per graph input, recorded in the model contract (`validation.preprocessing`) and in `doc/reference/`:

| Field | Examples seen in practice |
|---|---|
| Decode and channel order | RGB (PIL) vs BGR (cv2); "no RGB swap" must be stated, not implied |
| Value range and normalisation | 0-1 then ImageNet mean/std; 0-255 minus mean with std 1; 0-1 only with no mean/std at all |
| Resize rule | short side to N with a long-side cap; square squash; cover plus centre crop; letterbox with pad value; interpolation (PIL bilinear vs cv2 bilinear vs bicubic) |
| Order of operations | normalise then resize vs resize then normalise (they differ near the edges and at padding) |
| Pad / canvas | fixed canvas size, which edge is padded (bottom/right), pad value, and whether a mask input exists |
| Camera or calibration inputs | matrices rescaled with the image (for example lidar2img scaled by the resize), units, frame |
| Integer and bool inputs | valid ranges (token ids, indices), what a masked or invalid slot must contain |
| Host-side work | everything outside the graph that the host must do: tokenisation, embedding lookup, decode, NMS, top-k |

A fixed canvas is part of the contract. Recording only "resize to 800 / 1333" is incomplete when the graph takes
800x1344: say what fills the rest. If the graph has no padding-mask input, the pad region is seen by the model as data, so
the pad value and edges are not optional.

### Rules

1. The graph never tells you. Do not infer the convention from the ONNX itself, from a sibling model, or from the repo's
   config alone: configs drift from checkpoints. One driving model's repo config named ImageNet RGB mean/std, while the
   checkpoint's own loader used BGR, mean 103.5/116.3/123.7, std 1.
2. Take the candidate from the model's own source (its test pipeline, preprocessor config, or eval script), then test it.
   A candidate that is only read from a script is labelled **unconfirmed** until a behavioural check supports it.
3. Work from the model source you were given. If you come across other copies of the model (another export, a
   checkpoint or reference implementation elsewhere, a delivered ONNX of the same model), do not use them to settle the
   convention or to help the conversion. Report what you found and where, and ask for permission before using it.
4. Check the host pipeline you write against the source's own pipeline classes on real images: bit-identical, or the
   difference stated. This is an exact check and is separate from the evidence below.
5. State what the evidence can and cannot separate. Statistics do not separate RGB from BGR; a photo set with no people
   cannot separate channel order from a person-class score.

### Evidence, weakest to strongest

Run each on real photographs (or the contract's real samples), using the ORIGINAL model and the ONNX, with the criteria
written before the run (the same discipline as the verification checks). Keep these as contract evidence: they should not
gate delivery of the conversion, because they test the convention, not the graph.

1. **First-layer statistics.** For a model whose first normalisation layer has stored statistics, compute
   `var(input of first BatchNorm) / running_var` (median over channels) for each candidate. Natural data under the right
   convention is near 1 (accept roughly 0.3..3, or 0.1..10 for a wide backbone); a wrong value scale is off by 10x or more.
   This separates scale, not channel order or small mean errors. It needs real photographs or images rescaled to natural
   contrast: pure noise is not a valid input.
2. **Documented vs wrong candidates, behaviour.** Run the original on 10+ real photos under the documented convention and
   under 3-4 deliberately wrong ones (no normalisation, ImageNet mean/std when the checkpoint expects another, BGR/RGB
   swapped, raw 0-255). The documented one must give confident, plausible outputs (detections of expected classes, expected
   segmentation classes, a description that mentions what is in the photo) and must beat every wrong candidate on the same
   measure. A near-blind model (low scores, chance outputs) means the convention is wrong.
3. **Ground truth** on labelled samples when a dataset is available and its licence allows. For tasks with no ground truth
   at hand, report the proxy honestly (for example "person/vehicle detections per photo") and say which variants it cannot
   separate. Use only data the contract allows (licence, privacy and project restrictions).

If every check passes, record the convention as confirmed with the evidence list. If only the exact host-pipeline check and
the statistics ran, record it as "from the source pipeline, unconfirmed by behaviour". Never record "verified" for a
convention that only the graph-equivalence check touched.

### Using the convention in the converter flow

- Put real inputs through `verify.py --inputs FILE.npz` as well as the synthetic kinds, with feeds built by the host
  pipeline. Synthetic randn can miss ranges that real data reaches (saturated activations, large mean-to-std ratios in
  LayerNorm, all-masked rows).
- Use `--input-spec FILE.json` for ids, masks and integer inputs so that they stay in valid ranges. The default random int
  in 0..3 is only a small valid index, not a valid token.
- Include inputs that exercise every data-dependent path and every padding case the contract allows: a smaller image on the
  fixed canvas, a first frame with no state, an empty selection.
- Order matters: build the host preprocessing first, check it against the source, then generate goldens from it. Do not
  generate goldens first and fit the preprocessing afterwards.
- Hand the constants to the TTNN stage as the default of the host preprocessing, not as a comment.

## Interpreting mismatches

- Compare intermediate tensors first: each ONNX node is one line named after its output (`verify.py --taps-auto N` does this for you).
- The ONNX export can be wrong. Example: in one detection model, when a data-dependent selection kept nothing,
  ORT built a wrongly shaped tensor (a Reshape-0 bug), so some outputs differed from the plain PyTorch
  result, which matched the dynamic variant and the intended semantics. Prove which side is right with an
  independent reference, record such cases in the README, and do not move the generated code toward ORT.
- Precision: generated code runs fp32 even where ONNX inputs are fp64.
