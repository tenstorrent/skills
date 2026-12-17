# Provenance

Snapshot of the ONNX-to-PyTorch tools used for a computer vision model export, written by a Claude session.
SHA-256 of the files as originally packaged (the plugin snapshot this working copy started from):

- compare_variants.py  ef370d7986db845adafff0a3f40463d6456103627b89a8bd9c438e14de2e8980
- examples/static_selection_rewrite.py  008602d2339f84f6ba2a8c30b06f8a6f564f3db150e4422dd568bf8e12dd5fce
- onnx_ops.py  c7bcd3d5280a3ed9ade23762df6f6f4e325123c04e3e10d39069b9bf47e9e511
- onnx_to_torch.py  33c3678cd2a5ebc0978ff9693bf6c5486d3959b462730d0e97f7027a1fad84d1
- verify.py  ab89ec2ca4988dad08f265f90368c64ea05a15752734c79102f28f5ced5f5e10

Changes made when packaging: the helper module was renamed `onnx_ops.py`, and model-specific graph rewrites
were made opt-in (`--rewrite`) instead of applied by default; the example rewrite lives under `examples/`.

Verified when packaged: one converted graph was regenerated with these tools and the example rewrite, and
checked against ONNX Runtime on two seeds (OK, max relative error 3.8e-05 and 1.7e-05). Without the rewrite it
generated and passed on one seed. Other graphs and other models were not re-run.

## Revision: working copy v2 (tools improved after eight conversions)

Added after the snapshot was used to convert ResNet50, YOLOv8, UNet, ViT, SegFormer, Swin Transformer, DETR and
Deformable DETR from their delivered ONNX files (each of those runs needed hand-extended copies of the tools). The
extensions were merged back, so the tools now need no hand edits for those eight models. `CHANGES.md` (working copy
root) lists every change and the sha256 of the new files; `doc/VALIDATION.md` has the evidence.

- `onnx_to_torch.py`: `--scan` (all gaps at once), emitters for LayerNormalization, InstanceNormalization, BatchNormalization,
  Dropout, Pad, Erf, Gelu, Sin, Cos, TopK, Resize (nearest, linear), ConvTranspose and Conv/MaxPool in 1-D and 3-D, loud failures
  naming node/op/attribute/value, optimizer OFF by default (`--optimize`, `--no-fold`), `departures.txt`.
- `verify.py`: per-output metrics, warm-up, input kinds, coverage, `--fp64`, `--taps`.
- `onnx_ops.py`: Reshape `allowzero`, ORT-exact `resize_linear`.
- Tested with: `tools/check_emitters.py` (434 ORT one-node and fragment cases, run in default, `--optimize` and `--no-fold` mode,
  plus 17 negative controls that must fail), `tools/scan_hazards.py` (synthetic hazards), `tools/validate_models.py` (regenerates each
  delivered ONNX, verifies against ORT, real-photo and per-output checks, torch-only run, deletes the weights), `tools/broken_model_demo.py`
  (a deliberately wrong LayerNorm eps must be flagged). Models: the eight listed above, from the delivered ONNX only.
- Not tested: any hardware, any TTNN code, any model outside those eight, dynamic shapes, opsets below 16, training-mode ops.

Extend a copy per model; never edit the plugin snapshot in place.

Note on the merge (2026-12-17): the machine-specific drivers validate_models.py and broken_model_demo.py (hard-coded paths to the delivery and scratch dirs) are NOT shipped here; they live with the validation record in the working copy /proj_sw/user_dev/edmundlee/model_bringup/onnx_to_torch_tools_v2/tools/ together with doc/VALIDATION.md. The pre-merge plugin directory is archived at onnx_to_torch_tools_v2/doc/plugin_onnx_to_pytorch_before_merge.tgz (no git history exists here).
