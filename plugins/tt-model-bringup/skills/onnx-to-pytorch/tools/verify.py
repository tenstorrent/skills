"""Check generated plain-PyTorch models against onnxruntime on the original ONNX.

usage: verify.py ONNX_ROOT PY_ROOT [relpath.onnx ...]
env: SEED (default 1), GRID_SAMPLE_IMPL (decomposed|torch)
"""
import importlib.util
import os
import sys
import time

import numpy as np
import onnx
import onnxruntime as ort
import torch

NP = {onnx.TensorProto.FLOAT: np.float32, onnx.TensorProto.DOUBLE: np.float64, onnx.TensorProto.INT64: np.int64}


def load_module(py_path, root):
    if root not in sys.path:
        sys.path.insert(0, root)
    spec = importlib.util.spec_from_file_location(os.path.basename(py_path)[:-3], py_path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def make_inputs(m, rng):
    inits = {i.name for i in m.graph.initializer}
    feeds = {}
    for i in m.graph.input:
        if i.name in inits:
            continue
        t = i.type.tensor_type
        shape = [d.dim_value for d in t.shape.dim]
        if i.name == "lidar2img":  # plausible projection: identity + small noise
            a = np.tile(np.eye(4), (*shape[:-2], 1, 1)) + 0.01 * rng.standard_normal(shape)
        else:
            a = rng.standard_normal(shape)
        feeds[i.name] = a.astype(NP[t.elem_type])
    return feeds


def main():
    onnx_root, py_root, *only = sys.argv[1:]
    sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
    from onnx_to_torch import py_name
    sys.path.insert(0, py_root)
    import onnx_ops
    onnx_ops.GRID_SAMPLE_IMPL = os.environ.get("GRID_SAMPLE_IMPL", "decomposed")
    files = only or sorted(os.path.relpath(os.path.join(dp, f), onnx_root)
                           for dp, _, fs in os.walk(onnx_root) for f in fs if f.endswith(".onnx"))
    torch.set_grad_enabled(False)
    seed = int(os.environ.get("SEED", "1"))
    for rel in files:
        t0 = time.time()
        try:
            path = os.path.join(onnx_root, rel)
            m = onnx.load(path, load_external_data=False)
            so = ort.SessionOptions(); so.intra_op_num_threads = 8; so.inter_op_num_threads = 1
            sess = ort.InferenceSession(path, so, providers=["CPUExecutionProvider"])
            feeds = make_inputs(m, np.random.default_rng(seed))
            ref = sess.run(None, feeds)

            base = os.path.join(py_root, py_name(rel))
            mod = load_module(base + ".py", py_root)
            net = mod.Model().eval()
            net.load_onnx_state_dict(torch.load(base + ".weights.pt", weights_only=True))
            out = net(*[torch.from_numpy(feeds[k]) for k in mod.Model.INPUTS])

            worst, detail = 0.0, []
            for o, r, t in zip(m.graph.output, ref, out):
                t = t.numpy()
                if t.shape != r.shape:
                    detail.append(f"{o.name}: shape {t.shape} vs {r.shape}")
                    worst = np.inf
                    continue
                fin = np.isfinite(r)
                err = (np.abs(t[fin].astype(np.float64) - r[fin]).max() if fin.any() else 0.0) / max(np.abs(r[fin]).max() if fin.any() else 1.0, 1e-6)
                worst = max(worst, err)
                if err >= 1e-3:
                    detail.append(f"{o.name}: rel_err {err:.2e}")
            status = "OK " if worst < 1e-3 else "MISMATCH"
            print(f"{status} {rel}: outputs={len(ref)} max_rel_err={worst:.2e} ({time.time() - t0:.0f}s)"
                  + (" | " + "; ".join(detail) if detail else ""), flush=True)
        except Exception as e:
            import traceback
            print(f"FAIL {rel}: {type(e).__name__}: {str(e)[:300]}", flush=True)
            traceback.print_exc(limit=4)


if __name__ == "__main__":
    main()
