"""Torch-only check of a generated model: proves it runs with nothing but torch installed and still matches ORT.

  save ONNX OUT.pt [seed ...]     (venv WITH onnxruntime) run ORT on randn / uniform(-1,1) inputs (float graph inputs only) and store
                                  inputs + ORT outputs in OUT.pt
  run  PY_ROOT MODULE IO.pt       (venv WITHOUT onnx/onnxruntime/onnxsim/numpy/PIL) import the generated module, load its weights, run
                                  the stored inputs, compare. Fails if any of those packages is importable. IO.pt may be this tool's
                                  format ({'inputs': [[tensor per graph input]], 'outputs': [[tensor per output]]}).
Pass bar: per output max|torch-ORT| / max|ORT| < 1e-3 (the verify.py bar). Exit status 1 on failure.
"""
import importlib
import importlib.util
import os
import sys


def save(onnx_path, out, seeds):
    import numpy as np
    import onnxruntime as ort
    import torch
    so = ort.SessionOptions()
    so.intra_op_num_threads = 8
    sess = ort.InferenceSession(onnx_path, so, providers=["CPUExecutionProvider"])
    ins_all, outs_all = [], []
    for seed in seeds:
        for kind in ("randn", "uniform"):
            rng = np.random.default_rng(seed)
            feeds = {}
            for i in sess.get_inputs():
                assert i.type == "tensor(float)", f"only float inputs supported here, got {i.name}: {i.type}"
                shp = [d if isinstance(d, int) else 1 for d in i.shape]
                feeds[i.name] = (rng.standard_normal(shp) if kind == "randn" else rng.uniform(-1, 1, shp)).astype(np.float32)
            outs = sess.run(None, feeds)
            ins_all.append([torch.from_numpy(v) for v in feeds.values()])
            outs_all.append([torch.from_numpy(o) for o in outs])
    torch.save({"inputs": ins_all, "outputs": outs_all}, out)
    print(f"saved {len(ins_all)} cases to {out}")


def run(root, name, io):
    present = [m for m in ("onnx", "onnxruntime", "onnxsim", "numpy", "PIL") if importlib.util.find_spec(m)]
    assert not present, f"not a clean env: {present}"
    import torch
    sys.path.insert(0, root)
    mod = importlib.import_module(name)
    net = mod.Model().eval()
    net.load_onnx_state_dict(torch.load(os.path.join(root, name + ".weights.pt"), weights_only=True))
    d = torch.load(io, weights_only=True)
    torch.set_grad_enabled(False)
    net(*d["inputs"][0])                       # untimed warm-up
    worst = 0.0
    for k, (xs, refs) in enumerate(zip(d["inputs"], d["outputs"])):
        outs = net(*xs)
        if not isinstance(outs, (tuple, list)):
            outs = (outs,)
        for j, (t, r) in enumerate(zip(outs, refs)):
            rel = ((t.float() - r.float()).abs().max() / r.float().abs().max().clamp_min(1e-6)).item()
            worst = max(worst, rel)
            print(f"  case {k} output {j} shape {tuple(r.shape)}: rel max-norm {rel:.2e}")
    loaded = sorted(m for m in sys.modules if m.split(".")[0] in ("onnx", "onnxruntime", "onnxsim", "numpy", "PIL"))
    print("onnx*/numpy/PIL modules loaded:", loaded or "none", "| torch", torch.__version__)
    ok = worst < 1e-3 and not loaded
    print(f"{'OK' if ok else 'FAIL'} torch-only run: {len(d['inputs'])} cases, worst rel {worst:.2e}")
    return 0 if ok else 1


if __name__ == "__main__":
    if len(sys.argv) >= 4 and sys.argv[1] == "save":
        save(sys.argv[2], sys.argv[3], [int(s) for s in sys.argv[4:]] or [1, 3])
    elif len(sys.argv) == 5 and sys.argv[1] == "run":
        sys.exit(run(*sys.argv[2:5]))
    else:
        print(__doc__)
        sys.exit(2)
