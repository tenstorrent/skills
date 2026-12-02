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
$PY -I $T/onnx_to_torch.py [--rewrite REWRITE.py ...] <ONNX_DIR> <OUT_DIR> [rel/path.onnx ...] | tee <OUT_DIR>/generate_log.txt
cp $T/onnx_ops.py <OUT_DIR>/
for s in 1 3; do SEED=$s $PY -I $T/verify.py <ONNX_DIR> <OUT_DIR>; done | tee <OUT_DIR>/verification_log.txt
```

`verify.py` takes `SEED` and `GRID_SAMPLE_IMPL=torch` (use `F.grid_sample` instead of the decomposition).
Pass criterion: every model `OK` (max relative error < 1e-3 on every output).

## What the converter assumes

| Area | Assumption in the snapshot | If your model differs |
|---|---|---|
| Shapes | static; onnxsim must infer them | pin dynamic input dims before conversion |
| Custom ops | only `com.microsoft` GridSample is remapped; any other custom domain stops the run | map to a standard op in `prepare` or write a helper and an emitter |
| Data-dependent selection | none handled by default; ops such as NonZero/GatherND are emitted as dynamic helpers. A model-specific rewrite is passed with `--rewrite` (example: `examples/static_selection_rewrite.py`, which assumes a NonZero -> Transpose -> GatherND chain and a single Range) | write a rewrite for your pattern, prove it exact against the dynamic version, document it |
| Op coverage | Add And ArgMin Cast Clip Concat ConstantOfShape Conv Div Equal Expand Flatten Gather GatherND Gemm Greater GreaterOrEqual GridSample Identity LayerNorm Less LessOrEqual Log MatMul Max MaxPool Mul NonZero Not Pow Range ReduceMax ReduceMean ReduceMin ReduceSum Relu Reshape ScatterND Shape Sigmoid Slice Softmax Split Sqrt Squeeze Sub Tile Transpose Unsqueeze Where | missing ops (for example ConvTranspose, Resize, Pad, Erf, Gelu, recurrent ops) raise `NotImplementedError`; add `op_<Type>` |
| Op variants | Conv/MaxPool symmetric pads; Gemm alpha=beta=1, no transA, 1-D bias; Slice static with positive step; ArgMin without select_last_index; GridSample bilinear + zeros; GatherND batch_dims=0 | extend the emitter or rewrite the node |
| Helpers | generated code imports `onnx_ops` (`nonzero`, decomposed `grid_sample`) | keep helpers built from simple torch ops |
| Verification | `verify.py` builds random feeds from the graph inputs | add inputs that reach every data-dependent path |

## Graph passes

1. `prepare`: remap GridSample, raise opset to 16, onnxsim constant folding and shape inference (retries
   without optimization if onnxsim's optimizer crashes).
2. Optional model-specific rewrites given with `--rewrite`, each followed by re-simplification (none by
   default; see `examples/`).
3. `remove_dead_nodes`, then `fuse_layernorm`.
4. Emission, one `op_<OpType>` method per ONNX op. Gemm/MatMul weights become `F.linear` with weights stored
   `[out, in]`. Constant-index ScatterND becomes slicing plus `torch.cat`. GridSample becomes a decomposed
   helper. Constants are buffers, never Python scalars inside tensors.

## Extending an emitter

Match ONNX semantics exactly. Known traps: Flatten is always 2-D; Reshape 0 copies the input dim; a
single-output Split must return a tensor, not a tuple; NonZero is `[rank, N]`; Concat skips empty inputs as
ORT does.

## Interpreting mismatches

- Compare intermediate tensors first: each ONNX node is one line named after its output.
- The ONNX export can be wrong. Example: in one detection model, when a data-dependent selection kept nothing,
  ORT built a wrongly shaped tensor (a Reshape-0 bug), so some outputs differed from the plain PyTorch
  result, which matched the dynamic variant and the intended semantics. Prove which side is right with an
  independent reference, record such cases in the README, and do not move the generated code toward ORT.
- Precision: generated code runs fp32 even where ONNX inputs are fp64.
