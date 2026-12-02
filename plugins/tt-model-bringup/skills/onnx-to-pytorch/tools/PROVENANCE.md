# Provenance

Snapshot of the ONNX-to-PyTorch tools used for a computer vision model export, written by a Claude session.
SHA-256 of the packaged files:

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

Extend a copy per model; never edit this snapshot in place.
