"""Compare two generated variants of one model (for example without and with a rewrite) on the same inputs.\nusage: compare_variants.py X.onnx A.py B.py SEED..."""
import os, sys
import numpy as np, onnx, torch
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from verify import load_module, make_inputs
onnx_path, a_py, b_py, seeds = sys.argv[1], sys.argv[2], sys.argv[3], sys.argv[4:]
m = onnx.load(onnx_path, load_external_data=False)
torch.set_grad_enabled(False)
nets = []
for py in (a_py, b_py):
    root = os.path.dirname(py)
    while not os.path.exists(os.path.join(root, "onnx_ops.py")):
        root = os.path.dirname(root)
    for k in [k for k in sys.modules if k == "onnx_ops"]:
        del sys.modules[k]
    sys.path.insert(0, root)
    mod = load_module(py, root)
    net = mod.Model().eval()
    net.load_onnx_state_dict(torch.load(py[:-3] + ".weights.pt", weights_only=True))
    nets.append((mod, net))
    sys.path.remove(root)
for s in seeds:
    feeds = make_inputs(m, np.random.default_rng(int(s)))
    outs = [net(*[torch.from_numpy(feeds[k]) for k in mod.Model.INPUTS]) for mod, net in nets]
    errs = []
    for name, a, b in zip(nets[0][0].Model.OUTPUTS, *outs):
        e = (a - b).abs().max().item() / max(a.abs().max().item(), 1e-6) if a.shape == b.shape else float("inf")
        errs.append(f"{name}={e:.1e}")
    print(f"seed {s}: " + " ".join(errs))
