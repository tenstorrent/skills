"""Check generated plain-PyTorch models against onnxruntime on the original ONNX.

usage: verify.py ONNX_ROOT PY_ROOT [relpath.onnx ...] [flags]
Stock-style use is unchanged:  SEED=3 verify.py ONNX_ROOT PY_ROOT   -> one final line per model, `OK  rel: outputs=N max_rel_err=...` or
`MISMATCH ...` / `FAIL ...`; pass = max relative error < 1e-3 on every output (per output: max|torch-ORT| / max|ORT|, floor 1e-6).
Exit status is 1 if any model is not OK. Before that line the tool now prints, per input kind and seed, one block per OUTPUT.

env     SEED (default 1; comma list "1,3" allowed), GRID_SAMPLE_IMPL (decomposed|torch), WARMUP (default 1; WARMUP=0 skips the warm-up)
flags
  --seeds 1,3         seeds (same as SEED)
  --kinds a,b,...     input kinds: randn, uniform (-1..1), smooth (low-frequency 1/f field), zeros, const_pos (+1), const_neg (-1),
                      extreme (randn x 1e2; diagnostic: NOT gated) and real (see --inputs). Default: all synthetic kinds except extreme-gated.
  --inputs DIR.npz    real inputs: arrays named like the graph inputs. A leading axis longer than the graph's batch dim (or one extra axis)
                      is iterated (real[0], real[1], ...). With --inputs and no --kinds, only the real kind is run.
  --input-spec F.json per-input overrides for synthetic kinds, e.g. {"ids": {"kind": "randint", "low": 0, "high": 100},
                      "mask": {"kind": "const", "value": 1}, "x": {"kind": "randn", "scale": 0.5}}. Default for bool: random bool;
                      int: random 0..3 (uint8: 0..255) = small valid indices; `lidar2img` gets identity + noise as before.
  --tol T             pass bar on max relative error (default 1e-3)
  --fp64              also evaluate the generated model in float64 and report per output: ORT vs fp64, torch(fp32) vs fp64, and a flag
                      `ORT noisier` / `torch noisier` when one side is > 3x the other. Diagnostic only unless --gate-fp64.
                      Lines of the generated code that hard-code float32/float16 are listed and patched to float64 in a temp copy of the module.
  --gate-fp64         additionally FAIL when the generated fp32 model is > 3x further from fp64 than ORT is (and > 1e-6 relative)
  --taps a,b,...      compare these intermediate ONNX values (names from the ORIGINAL onnx, exposed as extra outputs of a temp copy) with the
  --taps-auto N       generated forward() variable of the same name; N evenly spaced float node outputs are picked. Reports found-by-name,
                      renamed (same value under another name) and gone (folded/fused) with the errors. Uses the first kind/seed.
  --scratch DIR       directory for temp copies (taps, fp64 module); default $TMPDIR or /tmp; removed afterwards
  --quiet             only the final line per model

Warm-up: the torch model runs one untimed forward on the first feeds before anything is measured (an earlier test saw the first multi-threaded
forward intermittently off by ~3e-4 at torch.erf; not reproducible). The log reports whether that first (cold) call differs from the warm one.
"""
import importlib.util
import json
import os
import re
import sys
import tempfile
import time

import numpy as np
import onnx
import onnxruntime as ort
import torch

NP = {onnx.TensorProto.FLOAT: np.float32, onnx.TensorProto.DOUBLE: np.float64, onnx.TensorProto.INT64: np.int64,
      onnx.TensorProto.BOOL: np.bool_, onnx.TensorProto.UINT8: np.uint8, onnx.TensorProto.INT8: np.int8,
      onnx.TensorProto.INT16: np.int16, onnx.TensorProto.INT32: np.int32, onnx.TensorProto.FLOAT16: np.float16}
SYNTH_KINDS = ["randn", "uniform", "smooth", "zeros", "const_pos", "const_neg", "extreme"]
GATED_DIAGNOSTIC = {"extreme"}   # reported, not part of the pass decision (fp32 overflow / saturation makes ORT-vs-torch comparison meaningless there)


def load_module(py_path, root):
    if root not in sys.path:
        sys.path.insert(0, root)
    spec = importlib.util.spec_from_file_location(os.path.basename(py_path)[:-3], py_path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


# ---------------------------------------------------------------- inputs
def smooth_field(shape, rng):
    """low-frequency (1/f) field over the last two axes (the last one if rank 1), squashed to (-1, 1): image-like."""
    shape = list(shape)
    if len(shape) < 2:
        return np.tanh(np.cumsum(rng.standard_normal(shape)) / np.sqrt(max(shape[0], 1)))
    f = np.fft.fftfreq(shape[-1])[None, :] ** 2 + np.fft.fftfreq(shape[-2])[:, None] ** 2
    f[0, 0] = 1.0
    z = np.fft.ifft2(np.fft.fft2(rng.standard_normal(shape), axes=(-2, -1)) / f ** 0.5, axes=(-2, -1)).real
    return np.tanh(z / max(z.std(), 1e-12))


def synth(kind, shape, dtype, rng):
    if dtype is np.bool_:
        return rng.random(shape) < 0.5
    if dtype is np.uint8:
        return rng.integers(0, 256, shape).astype(dtype)
    if np.issubdtype(dtype, np.integer):
        return rng.integers(0, 4, shape).astype(dtype)
    if kind == "randn":
        a = rng.standard_normal(shape)
    elif kind == "uniform":
        a = rng.random(shape) * 2 - 1
    elif kind == "smooth":
        a = smooth_field(shape, rng)
    elif kind == "zeros":
        a = np.zeros(shape)
    elif kind == "const_pos":
        a = np.ones(shape)
    elif kind == "const_neg":
        a = -np.ones(shape)
    elif kind == "extreme":
        a = rng.standard_normal(shape) * 1e2
    else:
        raise ValueError(f"unknown input kind {kind}")
    return a.astype(dtype)


def from_spec(sp, shape, dtype, rng):
    k = sp.get("kind", "randn")
    if k == "randint":
        return rng.integers(sp.get("low", 0), sp.get("high", 4), shape).astype(dtype)
    if k == "const":
        return np.full(shape, sp.get("value", 0)).astype(dtype)
    if k == "randn":
        return (sp.get("scale", 1.0) * rng.standard_normal(shape) + sp.get("shift", 0.0)).astype(dtype)
    if k == "bool":
        return rng.random(shape) < sp.get("p", 0.5)
    raise ValueError(f"unknown --input-spec kind {k}")


def make_inputs(m, rng, kind="randn", spec=None):
    """Feeds for every non-initializer graph input of ONNX model m (stock signature kept: make_inputs(m, rng))."""
    inits = {i.name for i in m.graph.initializer}
    feeds = {}
    for i in m.graph.input:
        if i.name in inits:
            continue
        t = i.type.tensor_type
        shape = [d.dim_value for d in t.shape.dim]
        dt = NP[t.elem_type]
        if spec and i.name in spec:
            feeds[i.name] = from_spec(spec[i.name], shape, dt, rng)
        elif i.name == "lidar2img":  # plausible projection: identity + small noise
            feeds[i.name] = (np.tile(np.eye(4), (*shape[:-2], 1, 1)) + 0.01 * rng.standard_normal(shape)).astype(dt)
        else:
            feeds[i.name] = synth(kind, shape, dt, rng)
    return feeds


def real_feeds(m, npz):
    """-> list of (label, feeds) from an .npz whose arrays are named like the graph inputs."""
    z = np.load(npz)
    ins = [i for i in m.graph.input if i.name not in {x.name for x in m.graph.initializer}]
    missing = [i.name for i in ins if i.name not in z.files]
    if missing:
        raise KeyError(f"--inputs {npz}: arrays for graph inputs {missing} not found (have {z.files})")
    n, per = 1, []
    for i in ins:
        t = i.type.tensor_type
        shape = [d.dim_value for d in t.shape.dim]
        a = z[i.name].astype(NP[t.elem_type])
        if a.ndim == len(shape) + 1:
            per.append(list(a))
        elif a.ndim == len(shape) and a.shape[0] > shape[0] and list(a.shape[1:]) == shape[1:]:
            per.append([a[k:k + shape[0]] for k in range(0, a.shape[0], shape[0])])
        elif list(a.shape) == shape:
            per.append([a])
        else:
            raise ValueError(f"--inputs: array {i.name} has shape {a.shape}, graph input {shape}")
        n = max(n, len(per[-1]))
    return [(f"real[{k}]", {i.name: per[j][k if len(per[j]) > 1 else 0] for j, i in enumerate(ins)}) for k in range(n)]


# ---------------------------------------------------------------- metrics
def metrics(t, r):
    """per-output errors. rel = max|t-r| / max(max|r|, 1e-6) (the stock number); also L2 rel and the elementwise-floor rel."""
    r = np.asarray(r)
    t = np.asarray(t)
    if t.shape != r.shape:
        return dict(ok_shape=False, rel=np.inf, abs=np.inf, l2=np.inf, el=np.inf, el999=np.inf, mx=float(np.abs(r).max()) if r.size else 0.0,
                    note=f"shape {t.shape} vs {r.shape}")
    fin = np.isfinite(r)
    nf = ""
    if r.dtype.kind in "fc" and (np.isfinite(t) != fin).any():
        nf = f"non-finite pattern differs (ORT {int((~fin).sum())}, torch {int((~np.isfinite(t)).sum())})"
    r64 = r[fin].astype(np.float64)
    t64 = t[fin].astype(np.float64)
    if r64.size == 0:
        return dict(ok_shape=True, rel=np.inf if nf else 0.0, abs=0.0, l2=0.0, el=0.0, el999=0.0, mx=0.0, note=nf)
    d = np.abs(t64 - r64)
    mx = float(np.abs(r64).max())
    el = d / np.maximum(np.abs(r64), max(1e-3 * mx, 1e-30))
    return dict(ok_shape=True, abs=float(d.max()), rel=float("inf") if nf else float(d.max() / max(mx, 1e-6)),
                l2=float(np.linalg.norm(t64 - r64) / max(np.linalg.norm(r64), 1e-30)), el=float(el.max()), el999=float(np.percentile(el, 99.9)),
                mx=mx, note=nf)


def coverage(ref, t, err_abs):
    """cheap generic coverage of an output: class-channel argmax diversity, torch/ORT agreement, ambiguous rows. None if not applicable."""
    r = np.asarray(ref)
    if r.dtype.kind != "f" or r.ndim < 2 or r.ndim > 4:
        return None
    if r.ndim == 2:   # logits [N, C]: top-1 / top-5 agreement of row 0
        if r.shape[1] < 8:
            return None
        o = np.argsort(-r[0])[:5]; q = np.argsort(-np.asarray(t)[0])[:5]
        s = np.sort(r[0])[::-1]
        return f"top1 ORT={int(o[0])} torch={int(q[0])} equal={int(o[0]) == int(q[0])}, ordered top5 equal={list(o) == list(q)}, top1-top2 margin {s[0] - s[1]:.2e}"
    ax = 1 if (r.ndim == 4 or r.shape[1] <= r.shape[2]) else 2   # class axis: channels of NCHW, else the smaller of the last two axes
    k = r.shape[ax]
    if k < 8:
        return None
    a_o = r.argmax(axis=ax)
    a_t = np.asarray(t).argmax(axis=ax)
    rows = a_o.size
    distinct = len(np.unique(a_o))
    srt = np.sort(r, axis=ax)
    top = np.take(srt, [-1], axis=ax) - np.take(srt, [-2], axis=ax)
    amb = int((top < 2 * max(err_abs, 1e-12)).sum())
    msg = f"argmax over axis {ax} ({k} classes): {distinct} distinct over {rows} positions"
    if distinct <= 1 and rows > 1:
        msg += " [WEAK TEST: degenerate, every position picks the same class]"
    msg += f"; torch agrees on {100.0 * float((a_o == a_t).mean()):.2f}% (ambiguous positions, margin < 2x max abs err: {amb})"
    return msg


# ---------------------------------------------------------------- fp64 / taps helpers
def fp64_module(py_path, root, scratch, tag):
    """Load the generated module from a patched temp copy where float32/float16/bfloat16 dtype literals in forward() become float64.
    -> (module, [(line_no, text)] of patched lines, [caveats])"""
    src = open(py_path).read().split("\n")
    patched, caveats, in_fwd = [], [], False
    for i, l in enumerate(src):
        if l.strip().startswith("def forward"):
            in_fwd = True
        if in_fwd and re.search(r"torch\.(float32|float16|bfloat16)\b", l):
            patched.append((i + 1, l.strip()))
            src[i] = re.sub(r"torch\.(float32|float16|bfloat16)\b", "torch.float64", l)
        if in_fwd and "onnx_ops.resize_linear(" in l:
            caveats.append((i + 1, "onnx_ops.resize_linear computes its source indices/weights in float32 internally (not evaluated in float64)"))
    path = os.path.join(scratch, f"fp64_{tag}.py")
    open(path, "w").write("\n".join(src))
    spec = importlib.util.spec_from_file_location(f"fp64_{tag}", path)
    mod = importlib.util.module_from_spec(spec)
    sys.path.insert(0, root)
    try:
        spec.loader.exec_module(mod)
    finally:
        sys.path.remove(root)
    return mod, patched, caveats


def tap_run(net, args):
    """-> (outputs, dict of all locals of forward() at return)."""
    code = type(net).forward.__code__
    store = {}

    def prof(frame, event, arg):
        if event == "return" and frame.f_code is code:
            store.update(frame.f_locals)
    sys.setprofile(prof)
    try:
        out = net(*args)
    finally:
        sys.setprofile(None)
    return out, store


def pick_taps(m, n):
    outs = {o.name for o in m.graph.output}
    inf = onnx.shape_inference.infer_shapes(m)
    et = {v.name: v.type.tensor_type.elem_type for v in list(inf.graph.value_info)}
    cand = [o for nd in m.graph.node if nd.op_type != "Constant" for o in nd.output if o and o not in outs and et.get(o) == onnx.TensorProto.FLOAT]
    if not cand:
        return []
    idx = np.unique(np.linspace(0, len(cand) - 1, min(n, len(cand))).round().astype(int))
    return [cand[i] for i in idx]


def run_taps(path, m, taps, feeds, net, args, ident, scratch, quiet):
    """compare ORIGINAL-graph intermediates (temp copy with extra outputs) with the generated forward() variables of the same name."""
    outs = {o.name for o in m.graph.output}
    tm = onnx.ModelProto(); tm.CopyFrom(m)
    for w in taps:
        if w not in outs:
            tm.graph.output.append(onnx.helper.make_tensor_value_info(w, onnx.TensorProto.FLOAT, None))
    tpath = os.path.join(scratch, "taps_copy.onnx")
    onnx.save(tm, tpath)
    so = ort.SessionOptions(); so.intra_op_num_threads = 8; so.inter_op_num_threads = 1
    sess = ort.InferenceSession(tpath, so, providers=["CPUExecutionProvider"])
    names = [o.name for o in sess.get_outputs()]
    vals = dict(zip(names, sess.run(None, feeds)))
    del sess
    os.remove(tpath)
    _, loc = tap_run(net, args)
    tens = {k: v for k, v in loc.items() if isinstance(v, torch.Tensor)}
    bufs = dict(net.named_buffers())
    print(f"  TAPS: {len(taps)} requested from the ORIGINAL onnx (temp copy with extra outputs, deleted): first kind/seed; generated variables captured at return of forward()")
    found = renamed = gone = bad = 0
    for w in taps:
        r = vals[w]
        v = ident(w)
        how, t = None, None
        if v in tens:
            how, t = "variable", tens[v]
        elif v in bufs:
            how, t = "buffer(const, name kept)", bufs[v]
        if t is not None:
            tn = t.detach().cpu().numpy()
            if tn.size != r.size:
                how, t = None, None
        if t is not None:
            mt = metrics(tn.reshape(r.shape), r)
            found += 1
            flag = "" if mt["rel"] < 1e-3 else "  <-- MISMATCH"
            bad += mt["rel"] >= 1e-3
            print(f"    {w}: found by name as {how}{' (reshaped)' if tn.shape != r.shape else ''}; abs {mt['abs']:.2e} rel {mt['rel']:.2e} max|ref| {mt['mx']:.2e}{flag}")
            continue
        best = None
        for k, tt in list(tens.items()) + list(bufs.items()):
            if tt.numel() == r.size and tt.is_floating_point():
                mt = metrics(tt.detach().cpu().numpy().reshape(r.shape), r)
                if mt["rel"] < 1e-3 and (best is None or mt["rel"] < best[1]["rel"]):
                    best = (k, mt)
        if best:
            renamed += 1
            print(f"    {w}: RENAMED: same value (rel {best[1]['rel']:.2e}) under generated name '{best[0]}'")
        else:
            gone += 1
            print(f"    {w}: GONE: no generated variable/buffer of that name or value (folded into a constant, fused or removed by onnxsim; see departures.txt)")
    print(f"  TAPS summary: found by name {found} ({bad} mismatching), renamed {renamed}, gone {gone} of {len(taps)}")
    return bad


# ---------------------------------------------------------------- main
def parse(argv):
    o = dict(seeds=[int(s) for s in os.environ.get("SEED", "1").split(",")], kinds=None, inputs=None, spec=None, tol=1e-3, fp64=False, gate64=False,
             taps=[], taps_auto=0, scratch=None, quiet=False)
    pos, it = [], iter(argv)
    for a in it:
        if a == "--seeds":
            o["seeds"] = [int(s) for s in next(it).split(",")]
        elif a == "--kinds":
            o["kinds"] = next(it).split(",")
        elif a == "--inputs":
            o["inputs"] = next(it)
        elif a == "--input-spec":
            o["spec"] = json.load(open(next(it)))
        elif a == "--tol":
            o["tol"] = float(next(it))
        elif a == "--fp64":
            o["fp64"] = True
        elif a == "--gate-fp64":
            o["fp64"] = o["gate64"] = True
        elif a == "--taps":
            o["taps"] = next(it).split(",")
        elif a == "--taps-auto":
            o["taps_auto"] = int(next(it))
        elif a == "--scratch":
            o["scratch"] = next(it)
        elif a == "--quiet":
            o["quiet"] = True
        elif a in ("-h", "--help"):
            print(__doc__); sys.exit(0)
        elif a.startswith("--"):
            raise SystemExit(f"unknown flag {a}\n{__doc__}")
        else:
            pos.append(a)
    if o["kinds"] is None:
        o["kinds"] = ["real"] if o["inputs"] else ["randn", "uniform", "smooth", "zeros", "const_pos", "const_neg", "extreme"]
    return o, pos


def main():
    o, pos = parse(sys.argv[1:])
    onnx_root, py_root, *only = pos
    sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
    from onnx_to_torch import py_name, ident
    sys.path.insert(0, py_root)
    import onnx_ops
    onnx_ops.GRID_SAMPLE_IMPL = os.environ.get("GRID_SAMPLE_IMPL", "decomposed")
    files = only or sorted(os.path.relpath(os.path.join(dp, f), onnx_root)
                           for dp, _, fs in os.walk(onnx_root) for f in fs if f.endswith(".onnx"))
    torch.set_grad_enabled(False)
    warm = os.environ.get("WARMUP", "1") != "0"
    bad_models = 0
    for rel in files:
        t0 = time.time()
        scratch = tempfile.mkdtemp(prefix="verify_", dir=o["scratch"])
        P = (lambda *a, **k: None) if o["quiet"] else (lambda *a, **k: print(*a, **k, flush=True))
        try:
            path = os.path.join(onnx_root, rel)
            m = onnx.load(path, load_external_data=False)
            so = ort.SessionOptions(); so.intra_op_num_threads = 8; so.inter_op_num_threads = 1
            sess = ort.InferenceSession(path, so, providers=["CPUExecutionProvider"])
            base = os.path.join(py_root, py_name(rel))
            mod = load_module(base + ".py", py_root)
            net = mod.Model().eval()
            net.load_onnx_state_dict(torch.load(base + ".weights.pt", weights_only=True))
            onames = [x.name for x in m.graph.output]
            runs = []
            for kind in o["kinds"]:
                if kind == "real":
                    if not o["inputs"]:
                        raise SystemExit("kind 'real' needs --inputs DIR.npz")
                    runs += [(lab, 0, f) for lab, f in real_feeds(m, o["inputs"])]
                else:
                    runs += [(kind, s, None) for s in (o["seeds"][:1] if kind in ("zeros", "const_pos", "const_neg") else o["seeds"])]   # seed-independent kinds once
            worst, detail, cold_note, ncmp = 0.0, [], "", 0
            net64 = None
            tapped = False
            for kind, seed, feeds in runs:
                if feeds is None:
                    feeds = make_inputs(m, np.random.default_rng(seed), kind, o["spec"])
                ref = sess.run(None, feeds)
                args = [torch.from_numpy(feeds[k]) for k in mod.Model.INPUTS]
                if warm and not cold_note:   # cold vs warm: the first forward of this process, then the measured one
                    cold = net(*args)
                    warmo = net(*args)
                    dc = max((float(np.abs(c.numpy().astype(np.float64) - w.numpy().astype(np.float64)).max()) if c.numel() and c.is_floating_point() else 0.0)
                             for c, w in zip(cold, warmo)) if len(cold) else 0.0
                    cold_note = f"cold (first) forward vs warm forward: max abs difference {dc:.2e}" + (" (IDENTICAL)" if dc == 0 else " (DIFFERS)")
                    P(f"  warm-up: {cold_note}")
                out = net(*args)
                label = f"{kind} seed={seed}" if not kind.startswith("real") else kind
                gated = kind not in GATED_DIAGNOSTIC
                outs64 = None
                if o["fp64"]:
                    if net64 is None:
                        mod64, patched, caveats = fp64_module(base + ".py", py_root, scratch, "m")
                        net64 = mod64.Model().eval()
                        net64.load_onnx_state_dict(torch.load(base + ".weights.pt", weights_only=True))
                        net64 = net64.double()
                        P(f"  fp64: {len(patched)} forward() line(s) hard-code a 32/16-bit float dtype and were patched to float64 in a temp copy of the module"
                          + ("".join(f"\n      line {n}: {t}" for n, t in patched[:12]) + ("\n      ..." if len(patched) > 12 else "")))
                        for n, c in caveats:
                            P(f"  fp64 CAVEAT line {n}: {c}")
                    args64 = [a.double() if a.is_floating_point() else a for a in args]
                    outs64 = [x.detach().numpy() for x in net64(*args64)]
                for j, (on, r, t) in enumerate(zip(onames, ref, out)):
                    tn = t.numpy()
                    mt = metrics(tn, r)
                    ncmp += 1
                    if gated:
                        worst = max(worst, mt["rel"])
                    if mt["rel"] >= o["tol"] and gated:
                        detail.append(f"{on}[{label}]: rel_err {mt['rel']:.2e}" + (f" ({mt['note']})" if mt["note"] else ""))
                    line = (f"  {label:16s} {on}: shape {tuple(r.shape)} max|ref| {mt['mx']:.3e} | abs {mt['abs']:.2e} | rel(max-norm) {mt['rel']:.2e} "
                            f"L2 {mt['l2']:.2e} elementwise(floor 1e-3*max) max {mt['el']:.2e} p99.9 {mt['el999']:.2e}"
                            + ("" if gated else "  [not gated]") + (f" | {mt['note']}" if mt["note"] else ""))
                    if r.dtype.kind in "biu":
                        line += f" | exact-equal {bool(np.array_equal(tn, r))}"
                    P(line)
                    cv = coverage(r, tn, mt["abs"]) if mt["ok_shape"] and r.dtype.kind == "f" else None
                    if cv:
                        P(f"      coverage: {cv}")
                    if outs64 is not None and r.dtype.kind == "f" and outs64[j].shape == r.shape:
                        t64 = outs64[j]
                        e_o, e_t = metrics(r, t64), metrics(tn, t64)
                        ro, rt = e_o["rel"], e_t["rel"]
                        flag = "ORT noisier (ORT error > 3x torch error)" if ro > 3 * rt and ro > 1e-7 else (
                            "torch noisier (torch error > 3x ORT error)" if rt > 3 * ro and rt > 1e-7 else "comparable")
                        P(f"      fp64: ORT vs fp64 abs {e_o['abs']:.2e} rel {ro:.2e} | torch(fp32) vs fp64 abs {e_t['abs']:.2e} rel {rt:.2e} | {flag}")
                        if o["gate64"] and rt > 3 * ro and rt > 1e-6:
                            worst = max(worst, 1.0)
                            detail.append(f"{on}[{label}]: torch fp32 is {rt / max(ro, 1e-30):.1f}x further from fp64 than ORT (--gate-fp64)")
                if (o["taps"] or o["taps_auto"]) and not tapped:
                    tapped = True
                    taps = o["taps"] or pick_taps(m, o["taps_auto"])
                    bad = run_taps(path, m, taps, feeds, net, args, ident, scratch, o["quiet"])
                    if bad:
                        worst = max(worst, 1.0)
                        detail.append(f"{bad} tap(s) mismatch")
            status = "OK " if worst < o["tol"] else "MISMATCH"
            bad_models += status != "OK "
            print(f"{status} {rel}: outputs={len(onames)} max_rel_err={worst:.2e} ({time.time() - t0:.0f}s)"
                  + (" | " + "; ".join(detail[:6]) if detail else "")
                  + f" | kinds={','.join(o['kinds'])} seeds={','.join(map(str, o['seeds']))} comparisons={ncmp}", flush=True)
        except Exception as e:  # noqa: BLE001
            import traceback
            bad_models += 1
            print(f"FAIL {rel}: {type(e).__name__}: {str(e)[:300]}", flush=True)
            traceback.print_exc(limit=4)
        finally:
            import shutil
            shutil.rmtree(scratch, ignore_errors=True)
    return 1 if bad_models else 0


if __name__ == "__main__":
    sys.exit(main())
