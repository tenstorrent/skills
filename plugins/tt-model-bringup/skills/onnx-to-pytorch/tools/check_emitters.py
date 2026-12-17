"""Per-emitter regression harness for onnx_to_torch.py: one-node (or small-subgraph) ONNX models, converted with the real pipeline
(prepare/onnxsim/emitter) and compared with ONNX Runtime; unsupported variants must be rejected loudly with a message that names the
node, the op, the attribute and the value.

Merged from the per-model test harnesses (every earlier case kept): YOLOv8 (Resize nearest), UNet (ConvTranspose), ViT (LayerNormalization,
Erf), SegFormer (Resize linear + the LN/Erf cases at its shapes), Deformable DETR (InstanceNormalization, GridSample, LN at its shapes,
attention fragments), plus NEW cases for what the default optimizer-OFF mode needs (BatchNormalization, Dropout, Pad) and the
loud-failure / fix list (Split num_outputs, Transpose without perm, Conv 1-D/3-D, MaxPool, Gemm, Reshape allowzero, Reduce*,
Gelu, Sin, Cos, TopK, Shape start/end, Cast dtypes, fuse_layernorm, generic attribute guard, --scan report, departures file).
Criterion: max|d| / max|ref| < 1e-5 unless a case says otherwise (nearest Resize, TopK, Split, Pad, Transpose, Cast: exact equality).

usage: check_emitters.py WORK_DIR [--optimize] [--no-fold] [--only SECTION[,SECTION]] [--neg-control NAME|all]
  --neg-control NAME  break one emitter on purpose and run the section(s) that cover it: the harness MUST report failures
                      (exit 0 = the control worked, i.e. it failed cases). `all` runs every control. Names: see CONTROLS.
  env NEG_CONTROL=1 is accepted as an alias for `--neg-control all`.
Exit status 0 = every case passed (normal run) / every control produced failures (--neg-control).
"""
import importlib.util, os, sys, io, contextlib
import numpy as np, onnx, onnxruntime as ort, torch
import torch.nn.functional as F
from onnx import TensorProto as TP, helper as h, numpy_helper as nh
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import onnx_to_torch as o2t
import onnx_ops

argv = sys.argv[1:]
OPTIMIZE = "--optimize" in argv
FOLD = "--no-fold" not in argv
ONLY = None
NEG = None
args = []
it = iter(argv)
for a in it:
    if a == "--only":
        ONLY = set(next(it).split(","))
    elif a == "--neg-control":
        NEG = next(it)
    elif a in ("--optimize", "--no-fold"):
        pass
    else:
        args.append(a)
if os.environ.get("NEG_CONTROL") and not NEG:
    NEG = "all"
work = args[0]
os.makedirs(work, exist_ok=True)
torch.set_grad_enabled(False)
torch.erf(torch.randn(197, 3072))      # process warm-up: torch's first erf call intermittently deviates by ~2e-4 (tools/torch_erf_first_call_probe.py)
rng = np.random.default_rng(0)
TOL = 1e-5
RES = []        # (section, case, ok)
STATS = []
SECTION = [""]


def safe(fn):
    """A case that raises (unexpected conversion error, ORT error) is recorded as FAILED, never aborts the section."""
    import functools
    @functools.wraps(fn)
    def w(name, *a, **k):
        try:
            return fn(name, *a, **k)
        except Exception as e:  # noqa: BLE001
            print(f"FAIL {name}: unexpected {type(e).__name__}: {str(e)[:300]}", flush=True)
            return rec(name, False)
    return w


def rec(name, ok):
    RES.append((SECTION[0], name, bool(ok)))
    return ok


# =============================================================== harness
def convert(name, m, optimize=None, fold=None):
    p = os.path.join(work, name + ".onnx")
    onnx.save(m, p)
    py = os.path.join(work, name + ".py")
    em, _ = o2t.generate(p, py, py[:-3] + ".weights.pt", name + ".onnx", optimize=OPTIMIZE if optimize is None else optimize,
                         fold=FOLD if fold is None else fold)
    return p, py


def load_net(name, py):
    spec = importlib.util.spec_from_file_location(name, py)
    mod = importlib.util.module_from_spec(spec); spec.loader.exec_module(mod)
    net = mod.Model().eval()
    net.load_onnx_state_dict(torch.load(py[:-3] + ".weights.pt", weights_only=True))
    return mod, net


@safe
def run_case(name, m, feeds, expect_text=None, interp=None, exact=False):
    p, py = convert(name, m)
    so = ort.SessionOptions(); so.intra_op_num_threads = 4
    ref = ort.InferenceSession(p, so, providers=["CPUExecutionProvider"]).run(None, feeds)[0]
    mod, net = load_net(name, py)
    out = net(*[torch.from_numpy(feeds[k]) for k in mod.Model.INPUTS])[0].numpy()
    src = open(py).read()
    call = [l.strip() for l in src.splitlines() if l.strip().startswith(("y =", "y="))]
    same = out.shape == ref.shape
    err = float(np.abs(out - ref).max()) if same else float("inf")
    rel = err / max(float(np.abs(ref).max()), 1e-30) if same else float("inf")
    ok = same and (np.array_equal(out, ref) if exact else rel < TOL)
    extra = ""
    if same and name.startswith("resize_lin"):
        extra = f" | bit-equal to ORT: {bool((out == ref).all())} ({int((out != ref).sum())}/{out.size} elements differ)"
        fe, fb = None, None
        if interp is not None:
            fi = interp(feeds["x"]).numpy()
            fe, fb = float(np.abs(fi - ref).max()), bool((fi == ref).all())
            extra += f"; F.interpolate vs ORT abs={fe:.1e} bit-equal={fb}"
        STATS.append((name, err, fe, bool((out == ref).all()), fb))
    if expect_text and expect_text not in src:
        ok = False; call.append(f"(expected '{expect_text}' in generated code)")
    print(f"{'OK  ' if ok else 'FAIL'} {name}: shape {tuple(ref.shape)} abs={err:.1e} rel={rel:.1e}{extra} | {' ; '.join(call) if call else '?'}", flush=True)
    return rec(name, ok)


def model(name, nodes, xshape, inits=(), outs=None, xdtype=TP.FLOAT, opset=18):
    outs = outs or [h.make_tensor_value_info("y", xdtype, [None] * len(xshape))]
    g = h.make_graph(nodes, name, [h.make_tensor_value_info("x", xdtype, xshape)], outs, [nh.from_array(v, k) for k, v in inits])
    m = h.make_model(g, opset_imports=[h.make_opsetid("", opset)]); m.ir_version = 10
    onnx.checker.check_model(m)
    return m


def must_reject(name, m, needle, extra=()):
    """The conversion must raise and the message must contain `needle` (and every string in `extra`)."""
    try:
        convert(name, m)
    except Exception as e:
        msg = str(e)
        good = needle in msg and all(x in msg for x in extra)
        print(f"{'OK  ' if good else 'FAIL'} {name}: rejected with {type(e).__name__}: {msg[:150].replace(chr(10), ' / ')}")
        return rec(name, good)
    print(f"FAIL {name}: was NOT rejected"); return rec(name, False)


# generic multi-input/multi-output case against ORT --------------------------------------------------------------------------
def build(name, nodes, inputs, inits=(), outs=None, opset=18, check=False):
    """inputs: dict name -> np array (dtype from the array); outs: list of (name, elem_type) (default one float 'y')."""
    ins = [h.make_tensor_value_info(k, h.np_dtype_to_tensor_dtype(v.dtype), list(v.shape)) for k, v in inputs.items()]
    outs = outs or [("y", TP.FLOAT)]
    g = h.make_graph(nodes, name, ins, [h.make_tensor_value_info(o, t, None) for o, t in outs], [nh.from_array(v, k) for k, v in inits])
    m = h.make_model(g, opset_imports=[h.make_opsetid("", opset)]); m.ir_version = 10
    mi = onnx.shape_inference.infer_shapes(m)   # graph outputs need a shape field: take the inferred types
    inferred = {o.name: o for o in mi.graph.output}
    for o in m.graph.output:
        if inferred[o.name].type.tensor_type.HasField("shape"):
            o.type.CopyFrom(inferred[o.name].type)
    if check:
        onnx.checker.check_model(m)
    return m


def cmp_msg(ref, out, tol):
    if ref.shape != out.shape:
        return False, f"SHAPE {out.shape} vs {ref.shape}"
    if ref.dtype != out.dtype:
        return False, f"DTYPE {out.dtype} vs {ref.dtype}"
    if ref.dtype.kind in "biu":
        eq = np.array_equal(ref, out)
        return eq, f"shape {tuple(ref.shape)} exact-equal={eq}"
    if tol == 0:
        eq = np.array_equal(ref, out, equal_nan=True)
        return eq, f"shape {tuple(ref.shape)} bit-exact={eq}"
    fin = np.isfinite(ref)
    if (np.isfinite(out) != fin).any():
        return False, f"non-finite pattern differs (ORT nonfinite {int((~fin).sum())}, torch {int((~np.isfinite(out)).sum())})"
    err = float(np.abs(out[fin] - ref[fin]).max()) if fin.any() else 0.0
    rel = err / max(float(np.abs(ref[fin]).max()) if fin.any() else 1.0, 1e-30)
    return rel < tol, f"shape {tuple(ref.shape)} abs={err:.1e} rel={rel:.1e} (tol {tol:g})"


@safe
def case(name, nodes, inputs, inits=(), outs=None, opset=18, tol=TOL, expect=(), exact=False, fold=None, optimize=None, forbid=(), check=False):
    """Convert and compare EVERY output with ORT. exact=True: bit-equal. expect/forbid: strings that must / must not occur in the generated code."""
    m = build(name, nodes, inputs, inits, outs, opset, check)
    p, py = convert(name, m, optimize, fold)
    so = ort.SessionOptions(); so.intra_op_num_threads = 4
    refs = ort.InferenceSession(p, so, providers=["CPUExecutionProvider"]).run(None, dict(inputs))
    mod, net = load_net(name, py)
    targs = [torch.from_numpy(inputs[k]) for k in mod.Model.INPUTS]
    cold_t = net(*targs)         # torch's FIRST multi-threaded call of a process intermittently deviates at torch.erf (~2e-4, fp64 check: tools/torch_erf_first_call_probe.py); keep the warm call
    outs_t = net(*targs)
    cold_diff = max((float(np.abs(a_.numpy().astype(np.float64) - b_.numpy().astype(np.float64)).max()) for a_, b_ in zip(cold_t, outs_t)
                     if a_.is_floating_point() and a_.shape == b_.shape and a_.numel()), default=0.0)
    src = open(py).read()
    good, msgs = True, []
    for r, t in zip(refs, outs_t):
        g_, msg = cmp_msg(r, t.numpy(), 0.0 if exact else tol)
        good &= g_; msgs.append(msg)
    miss = [t for t in expect if t not in src]
    bad = [t for t in forbid if t in src]
    good = good and not miss and not bad
    if cold_diff > (0 if exact else tol):
        msgs.append(f"[torch first (cold) call differed from the second by {cold_diff:.1e}; compared the warm call]")
    print(f"{'OK  ' if good else 'FAIL'} {name}: {' | '.join(msgs)}" + (f" | missing in generated code: {miss}" if miss else "") + (f" | forbidden present: {bad}" if bad else ""), flush=True)
    return rec(name, good)


def attr_nodes(op, ins, outs=("y",), **attrs):
    return [h.make_node(op, list(ins), list(outs), name=f"{op}_0", **attrs)]


X = lambda *s, sc=1.0, sh=0.0: (sh + sc * rng.standard_normal(s)).astype(np.float32)
SECTIONS = {}


def section(fn):
    SECTIONS[fn.__name__[4:]] = fn
    return fn


# =============================================================== LayerNormalization (ViT, SegFormer, Deformable DETR cases)
def ln_case(name, xshape, wshape, bias=True, expect=None, scale_x=1.0, shift=0.0, wvals=None, **attrs):
    x = (shift + scale_x * rng.standard_normal(xshape)).astype(np.float32)
    w = (wvals if wvals is not None else 1 + 0.3 * rng.standard_normal(wshape)).astype(np.float32)
    inits = [("w", w)] + ([("b", (0.2 * rng.standard_normal(wshape)).astype(np.float32))] if bias else [])
    node = h.make_node("LayerNormalization", ["x"] + [k for k, _ in inits], ["y"], name="LayerNormalization_0", **attrs)
    return run_case(name, model(name, [node], xshape, inits), {"x": x}, expect)


@safe
def ln_fp64_case(name, shift, eps=9.999999974752427e-07, shape=(1, 197, 768)):
    """row mean offset >> row std: ORT's fp32 LayerNormalization loses accuracy (NaN at offset 1000 in the ViT test): judge torch against fp64 numpy."""
    c = shape[-1]
    x = (shift + rng.standard_normal(list(shape))).astype(np.float32)
    w = (1 + 0.3 * rng.standard_normal(c)).astype(np.float32); b = (0.2 * rng.standard_normal(c)).astype(np.float32)
    node = h.make_node("LayerNormalization", ["x", "w", "b"], ["y"], axis=-1, epsilon=eps, stash_type=1)
    p, py = convert(name, model(name, [node], list(shape), [("w", w), ("b", b)]))
    so = ort.SessionOptions(); so.intra_op_num_threads = 4
    r_ort = ort.InferenceSession(p, so, providers=["CPUExecutionProvider"]).run(None, {"x": x})[0]
    mod, net = load_net(name, py)
    t = net(torch.from_numpy(x))[0].numpy()
    x64 = x.astype(np.float64); mu = x64.mean(-1, keepdims=True); var = ((x64 - mu) ** 2).mean(-1, keepdims=True)
    ref64 = (x64 - mu) / np.sqrt(var + eps) * w + b
    e_t = np.abs(t - ref64).max() / np.abs(ref64).max()
    good = bool(np.isfinite(t).all()) and e_t < 1e-4
    print(f"{'OK  ' if good else 'FAIL'} {name}: torch vs fp64 numpy rel={e_t:.1e}; ORT nan count {int(np.isnan(r_ort).sum())}/{r_ort.size}"
          f" (ORT vs fp64 rel={np.nanmax(np.abs(r_ort - ref64)) / np.abs(ref64).max():.1e} on its finite entries; torch matches fp64, so a torch/ORT gap here is ORT's fp32 error, not the emitter)")
    return rec(name, good)


@section
def sec_layernorm():
    # ViT: the model's own node (axis -1, eps 1e-6 as exported = 9.999999974752427e-07, stash_type 1, scale+bias)
    own = dict(axis=-1, epsilon=9.999999974752427e-07, stash_type=1)
    ln_case("ln_model_attrs", [1, 197, 768], [768], expect="F.layer_norm", **own)
    ln_case("ln_model_attrs_trained_like_scale", [1, 197, 768], [768], scale_x=3.0, shift=0.5, **own)
    ln_case("ln_model_attrs_mean_offset_1", [1, 197, 768], [768], shift=1.0, **own)
    ln_case("ln_model_attrs_tiny_variance_eps_matters", [1, 197, 768], [768], scale_x=1e-3, **own)
    ln_case("ln_model_attrs_no_attr_list", [1, 197, 768], [768])
    ln_case("ln_model_attrs_batch2", [2, 197, 768], [768], **own)
    ln_case("ln_model_attrs_no_bias", [1, 197, 768], [768], bias=False, **own)
    ln_case("ln_axis_positive_last", [2, 5, 16], [16], axis=2, epsilon=1e-5)
    ln_case("ln_axis_1_multi_dim", [2, 5, 16], [5, 16], axis=1, epsilon=1e-5)
    ln_case("ln_axis_0_all_dims", [3, 5, 4], [3, 5, 4], axis=0, epsilon=1e-5)
    ln_case("ln_axis_minus2", [2, 3, 5, 4], [5, 4], axis=-2, epsilon=1e-3)
    ln_case("ln_rank2", [7, 32], [32], axis=-1, epsilon=1e-6)
    ln_case("ln_rank1", [32], [32], axis=-1, epsilon=1e-6)
    ln_case("ln_rank4_nchw_last", [1, 3, 8, 8], [8], axis=-1, epsilon=1e-6)
    ln_case("ln_constant_row_zero_variance", [1, 4, 16], [16], axis=-1, epsilon=1e-6, scale_x=0.0, shift=2.5)
    for off in (5.0, 20.0, 50.0, 200.0, 1000.0):
        ln_fp64_case(f"ln_fp64_ref_offset_{int(off)}", off)
    # SegFormer: the model's four stage widths / token counts, eps 9.999999747378752e-06
    own = dict(axis=-1, epsilon=9.999999747378752e-06, stash_type=1)
    for c, n in ((32, 16384), (64, 4096), (160, 1024), (256, 256)):
        ln_case(f"seg_ln_model_attrs_C{c}", [1, n, c], [c], expect="F.layer_norm", **own)
    ln_case("seg_ln_model_attrs_sr_tokens_C32", [1, 256, 32], [32], expect="F.layer_norm", **own)
    ln_case("seg_ln_model_attrs_trained_like_scale", [1, 4096, 64], [64], scale_x=3.0, shift=0.5, **own)
    ln_case("seg_ln_model_attrs_mean_offset_1", [1, 4096, 64], [64], shift=1.0, **own)
    ln_case("seg_ln_model_attrs_tiny_variance_eps_matters", [1, 4096, 64], [64], scale_x=3e-3, **own)
    ln_case("seg_ln_model_attrs_no_attr_list", [1, 4096, 64], [64])
    ln_case("seg_ln_model_attrs_no_bias", [1, 4096, 64], [64], bias=False, **own)
    ln_case("seg_ln_axis_1_multi_dim", [2, 5, 16], [5, 16], axis=1, epsilon=1e-5)
    ln_case("seg_ln_constant_row_zero_variance", [1, 4, 16], [16], axis=-1, epsilon=1e-5, scale_x=0.0, shift=2.5)
    for off in (5.0, 50.0, 1000.0):
        ln_fp64_case(f"seg_ln_fp64_ref_offset_{int(off)}", off, 9.999999747378752e-06, (1, 4096, 64))
    # Deformable DETR: 12 x [1,22323,256], 17 x [1,300,256]
    ln_case("ddetr_ln_model_attrs_encoder_tokens_1x22323x256", [1, 22323, 256], [256], expect="F.layer_norm", **own)
    ln_case("ddetr_ln_model_attrs_decoder_queries_1x300x256", [1, 300, 256], [256], expect="F.layer_norm", **own)
    ln_case("ddetr_ln_model_attrs_trained_like_scale", [1, 22323, 256], [256], scale_x=3.0, shift=0.5, **own)
    ln_case("ddetr_ln_model_attrs_mean_offset_1", [1, 22323, 256], [256], shift=1.0, **own)
    ln_case("ddetr_ln_model_attrs_tiny_variance_eps_matters", [1, 300, 256], [256], scale_x=3e-3, **own)
    ln_case("ddetr_ln_model_attrs_no_attr_list", [1, 300, 256], [256])
    ln_case("ddetr_ln_model_attrs_no_bias", [1, 300, 256], [256], bias=False, **own)
    for off in (5.0, 50.0, 1000.0):
        ln_fp64_case(f"ddetr_ln_fp64_ref_offset_{int(off)}", off, 9.999999747378752e-06, (1, 1050, 256))
    # rejected variants
    m = model("ln_fp16", [h.make_node("LayerNormalization", ["x", "w", "b"], ["y"], axis=-1, epsilon=1e-5, stash_type=1)], [2, 8],
              [("w", np.ones(8, np.float16)), ("b", np.zeros(8, np.float16))], xdtype=TP.FLOAT16, outs=[h.make_tensor_value_info("y", TP.FLOAT16, [None, None])])
    must_reject("ln_fp16_rejected", m, "float32", ("LayerNormalization", "input dtype"))
    m = model("ln_mean_out", [h.make_node("LayerNormalization", ["x", "w", "b"], ["y", "mean", "inv"], axis=-1, epsilon=1e-5)], [2, 8],
              [("w", np.ones(8, np.float32)), ("b", np.zeros(8, np.float32))], outs=[h.make_tensor_value_info(k, TP.FLOAT, [None, None]) for k in ("y", "mean", "inv")])
    must_reject("ln_mean_invstd_outputs_rejected", m, "Mean/InvStdDev")


# =============================================================== Erf (ViT, SegFormer)
def erf_case(name, xshape, x=None):
    x = rng.standard_normal(xshape).astype(np.float32) * 2 if x is None else x.astype(np.float32)
    node = h.make_node("Erf", ["x"], ["y"], name="Erf_0")
    return run_case(name, model(name, [node], list(x.shape)), {"x": x}, "torch.erf")


def gelu_chain_case(name, shape, vit_order):
    x = (2 * rng.standard_normal(shape)).astype(np.float32)
    mulorder = (["x", "c"], ["d", "half"]) if vit_order else (["half", "c"], ["x", "d"])   # ViT: Mul(x,c) -> Mul(d,0.5); SegFormer: Mul(0.5,c) -> Mul(x,d)
    nodes = [h.make_node("Div", ["x", "sqrt2"], ["a"]), h.make_node("Erf", ["a"], ["b"]), h.make_node("Add", ["b", "one"], ["c"]),
             h.make_node("Mul", mulorder[0], ["d"]), h.make_node("Mul", mulorder[1], ["y"])]
    inits = [("sqrt2", np.array(1.4142135381698608, np.float32)), ("one", np.array(1.0, np.float32)), ("half", np.array(0.5, np.float32))]
    return run_case(name, model(name, nodes, list(shape), inits), {"x": x}, "torch.erf")


@section
def sec_erf():
    erf_case("erf_model_shape", [197, 3072])
    erf_case("erf_edge_values", None, x=np.array([-20, -6, -3, -1, -1e-3, -1e-20, 0, 1e-20, 1e-3, 1, 3, 6, 20, np.inf, -np.inf], np.float32))
    erf_case("erf_rank1", [64])
    erf_case("erf_rank5", [2, 3, 4, 3, 2])
    gelu_chain_case("gelu_chain_model_subgraph", (197, 3072), True)
    erf_case("seg_erf_model_shape_stage1", [1, 16384, 128])
    erf_case("seg_erf_model_shape_stage4", [1, 256, 1024])
    gelu_chain_case("seg_gelu_chain_model_subgraph_stage1", (1, 16384, 128), False)
    gelu_chain_case("seg_gelu_chain_model_subgraph_stage4", (1, 256, 1024), False)


# =============================================================== Resize
def yolo_resize_case(name, in_shape, scales=None, sizes=None, mode="nearest", coord="asymmetric", near="floor", expect=None):
    """YOLOv8 harness: roi omitted via empty name as in the exported model; nearest is pure indexing, so the criterion is exact equality."""
    x = rng.standard_normal(in_shape).astype(np.float32)
    if scales is not None:
        out_shape = [int(np.floor(i * s)) for i, s in zip(in_shape, scales)]
        inits = [("", None), ("scales", np.array(scales, np.float32))]
    else:
        out_shape = list(sizes)
        inits = [("", None), ("", None), ("sizes", np.array(sizes, np.int64))]
    node = h.make_node("Resize", ["x"] + [k for k, _ in inits], ["y"], name="Resize_0", mode=mode, coordinate_transformation_mode=coord, nearest_mode=near)
    g = h.make_graph([node], name, [h.make_tensor_value_info("x", TP.FLOAT, in_shape)], [h.make_tensor_value_info("y", TP.FLOAT, out_shape)],
                     [nh.from_array(v, k) for k, v in inits if k])
    m = h.make_model(g, opset_imports=[h.make_opsetid("", 18)]); m.ir_version = 10
    onnx.checker.check_model(m)
    return run_case(name, m, {"x": x}, expect, exact=True)


def resize_case(name, in_shape, scales=None, sizes=None, mode="linear", coord="half_pixel", near="floor", expect=None, x=None, interp=True):
    """SegFormer harness: one Resize node, roi omitted, scales or sizes initializer."""
    inits = []
    names = ["x", "", ""]
    if scales is not None:
        inits.append(("scales", np.array(scales, np.float32))); names[2] = "scales"
    if sizes is not None:
        inits.append(("sizes", np.array(sizes, np.int64))); names.append("sizes")
    while names[-1] == "":
        names.pop()
    attrs = dict(mode=mode, coordinate_transformation_mode=coord)
    if mode == "nearest":
        attrs["nearest_mode"] = near
    else:
        attrs.update(antialias=0, exclude_outside=0, extrapolation_value=0.0, keep_aspect_ratio_policy="stretch", cubic_coeff_a=-0.75, nearest_mode="floor")
    node = h.make_node("Resize", names, ["y"], name="Resize_0", **attrs)
    xv = (rng.standard_normal(in_shape) * 3).astype(np.float32) if x is None else x
    ip = None
    if mode == "linear" and interp and len(in_shape) == 4 and coord in ("half_pixel", "align_corners"):   # the only two F.interpolate can express
        def ip(a):
            n_out = [int(s) for s in (sizes[2:] if sizes is not None else [int(np.floor(in_shape[i] * np.float32(scales[i]))) for i in (2, 3)])]
            return F.interpolate(torch.from_numpy(a), size=n_out, mode="bilinear", align_corners=(coord == "align_corners"))
    return run_case(name, model(name, [node], in_shape, inits), {"x": xv}, expect, ip)


@section
def sec_resize():
    # ---- YOLOv8: nearest. the model's own node (nearest, asymmetric, floor, scales [1,1,2,2], roi omitted)
    yolo_resize_case("resize_model_attrs_small", [1, 3, 5, 7], scales=[1, 1, 2, 2], expect="F.interpolate")
    yolo_resize_case("resize_model_attrs_real_shape", [1, 128, 20, 20], scales=[1, 1, 2, 2], expect="F.interpolate")
    yolo_resize_case("resize_model_attrs_real_shape2", [1, 64, 40, 40], scales=[1, 1, 2, 2], expect="F.interpolate")
    yolo_resize_case("resize_scale3_nonsquare", [1, 2, 4, 5], scales=[1, 1, 3, 2], expect="F.interpolate")
    yolo_resize_case("resize_h_only", [1, 2, 4, 5], scales=[1, 1, 2, 1], expect="F.interpolate")
    yolo_resize_case("resize_1x1_to_4x4", [1, 3, 1, 1], scales=[1, 1, 4, 4], expect="F.interpolate")
    yolo_resize_case("resize_scale1p5", [1, 2, 10, 10], scales=[1, 1, 1.5, 1.5], expect="index_select")
    yolo_resize_case("resize_scale2p5_boundary", [1, 2, 6, 8], scales=[1, 1, 2.5, 2.5], expect="index_select")
    yolo_resize_case("resize_sizes_input", [1, 2, 5, 7], sizes=[1, 2, 9, 11], expect="index_select")
    yolo_resize_case("resize_sizes_input_int", [1, 2, 5, 7], sizes=[1, 2, 10, 14], expect="F.interpolate")
    yolo_resize_case("resize_down_half", [1, 2, 8, 8], scales=[1, 1, 0.5, 0.5], expect="index_select")
    yolo_resize_case("resize_down_0p4", [1, 2, 10, 10], scales=[1, 1, 0.4, 0.4], expect="index_select")
    yolo_resize_case("resize_identity", [1, 2, 4, 4], scales=[1, 1, 1, 1])
    yolo_resize_case("resize_channel_axis_rank3", [2, 3, 5], scales=[1, 2, 1], expect="index_select")
    yolo_resize_case("resize_rank5", [1, 2, 3, 4, 3], scales=[1, 1, 2, 2, 2], expect="index_select")
    for coord in ("half_pixel", "pytorch_half_pixel", "align_corners", "asymmetric"):
        for near in ("floor", "ceil", "round_prefer_floor", "round_prefer_ceil"):
            if coord == "asymmetric" and near == "floor":
                continue
            yolo_resize_case(f"resize_{coord}_{near}", [1, 2, 5, 6], scales=[1, 1, 2, 1.5], coord=coord, near=near)
    # ---- SegFormer: linear. the model's own three nodes (sizes input, roi/scales empty, half_pixel, antialias 0): 16/32/64 -> 128, 256 channels
    for hw in (16, 32, 64):
        resize_case(f"resize_lin_model_{hw}to128", [1, 256, hw, hw], sizes=[1, 256, 128, 128], expect="onnx_ops.resize_linear")
    resize_case("resize_lin_model_scales_input_8x", [1, 256, 16, 16], scales=[1, 1, 8, 8], expect="onnx_ops.resize_linear")
    resize_case("resize_lin_model_identity_removed_by_exporter", [1, 8, 128, 128], sizes=[1, 8, 128, 128])
    for coord in ("half_pixel", "pytorch_half_pixel", "align_corners", "asymmetric"):
        resize_case(f"resize_lin_{coord}_up2p5", [1, 3, 6, 8], scales=[1, 1, 2.5, 2.5], coord=coord)
        resize_case(f"resize_lin_{coord}_up_nonsquare_sizes", [1, 3, 5, 7], sizes=[1, 3, 9, 20], coord=coord)
        resize_case(f"resize_lin_{coord}_down_half", [1, 3, 8, 8], scales=[1, 1, 0.5, 0.5], coord=coord)
        resize_case(f"resize_lin_{coord}_down_0p4", [1, 3, 10, 10], scales=[1, 1, 0.4, 0.4], coord=coord)
        resize_case(f"resize_lin_{coord}_down_sizes_nonint", [1, 3, 13, 11], sizes=[1, 3, 5, 4], coord=coord)
        resize_case(f"resize_lin_{coord}_up_x3_h_only", [1, 3, 4, 5], scales=[1, 1, 3, 1], coord=coord)
        resize_case(f"resize_lin_{coord}_to_1x1", [1, 3, 5, 6], sizes=[1, 3, 1, 1], coord=coord)
        resize_case(f"resize_lin_{coord}_from_1x1", [1, 3, 1, 1], sizes=[1, 3, 4, 4], coord=coord)
        resize_case(f"resize_lin_{coord}_mixed_up_down", [1, 3, 6, 10], sizes=[1, 3, 11, 4], coord=coord)
    resize_case("resize_lin_batch2_c1", [2, 1, 7, 9], sizes=[2, 1, 15, 17])
    resize_case("resize_lin_large_scale_32to128_constant_input", [1, 2, 32, 32], sizes=[1, 2, 128, 128], x=np.full((1, 2, 32, 32), 1.7, np.float32))
    resize_case("resize_lin_ramp_exact_values", [1, 1, 4, 4], scales=[1, 1, 2, 2], x=np.arange(16, dtype=np.float32).reshape(1, 1, 4, 4))
    for nm, shp, sc in (("rank3_axis2", [2, 3, 5], [1, 1, 2.5]), ("rank5_dhw", [1, 2, 3, 4, 3], [1, 1, 2, 2, 2])):
        try:
            resize_case(f"resize_lin_{nm}", shp, scales=sc, interp=False)
        except Exception as e:
            print(f"NOTE resize_lin_{nm}: ORT/emitter raised {type(e).__name__}: {str(e)[:110]}")
    resize_case("resize_nearest_model_attrs_yolo_small", [1, 3, 5, 7], scales=[1, 1, 2, 2], mode="nearest", coord="asymmetric", near="floor", expect="F.interpolate")
    resize_case("resize_nearest_scale1p5", [1, 2, 10, 10], scales=[1, 1, 1.5, 1.5], mode="nearest", coord="asymmetric", near="floor", expect="index_select")
    resize_case("resize_nearest_down_half_half_pixel", [1, 2, 8, 8], scales=[1, 1, 0.5, 0.5], mode="nearest", coord="half_pixel", near="round_prefer_floor")
    # ---- unsupported variants must fail loudly
    def rs(**kw):
        a = dict(mode="linear", coordinate_transformation_mode="half_pixel"); a.update(kw)
        return model("rs", [h.make_node("Resize", ["x", "", "", "sizes"], ["y"], name="Resize_0", **a)], [1, 3, 8, 8], [("sizes", np.array([1, 3, 16, 16], np.int64))])
    must_reject("resize_lin_tf_crop_and_resize_rejected", rs(coordinate_transformation_mode="tf_crop_and_resize"), "coordinate_transformation_mode", ("Resize", "tf_crop_and_resize"))
    must_reject("resize_lin_exclude_outside_rejected", rs(exclude_outside=1), "exclude_outside", ("Resize",))
    must_reject("resize_lin_antialias_rejected", rs(antialias=1), "antialias", ("Resize",))
    must_reject("resize_cubic_rejected", rs(mode="cubic"), "mode", ("Resize", "cubic", "Resize_0"))
    must_reject("resize_nearest_antialias_rejected", rs(mode="nearest", antialias=1), "antialias", ("Resize",))
    must_reject("resize_keep_aspect_ratio_not_stretch_rejected", rs(keep_aspect_ratio_policy="not_larger"), "keep_aspect_ratio_policy", ("Resize",))
    roi = model("rs", [h.make_node("Resize", ["x", "roi", "", "sizes"], ["y"], name="Resize_0", mode="linear", coordinate_transformation_mode="half_pixel")], [1, 3, 8, 8],
                [("roi", np.array([0, 0, 0, 0, 1, 1, 1, 1], np.float32)), ("sizes", np.array([1, 3, 16, 16], np.int64))])
    must_reject("resize_roi_input_rejected", roi, "roi", ("Resize",))
    lin = [s for s in STATS if not s[0].startswith("resize_lin_model_identity")]
    fi = [s for s in lin if s[2] is not None]
    if lin:
        nb = [s[0] for s in lin if not s[3]]
        print(f"SUMMARY resize_linear vs ORT over {len(lin)} cases: max abs {max(s[1] for s in lin):.2e}; bit-equal in {sum(s[3] for s in lin)}/{len(lin)} "
              f"(not bit-equal: {nb}); F.interpolate (half_pixel/align_corners 4-D cases only, {len(fi)}): max abs {max(s[2] for s in fi):.2e}, bit-equal in {sum(s[4] for s in fi)}/{len(fi)}")


# =============================================================== ConvTranspose (UNet)
def ct_case(name, xshape, wshape, bias=True, expect=None, **attrs):
    x = rng.standard_normal(xshape).astype(np.float32)
    w = (0.3 * rng.standard_normal(wshape)).astype(np.float32)
    inits = [("w", w)] + ([("b", rng.standard_normal(wshape[1] * attrs.get("group", 1)).astype(np.float32))] if bias else [])
    node = h.make_node("ConvTranspose", ["x"] + [k for k, _ in inits], ["y"], name="ConvTranspose_0", **attrs)
    g = h.make_graph([node], name, [h.make_tensor_value_info("x", TP.FLOAT, xshape)],
                     [h.make_tensor_value_info("y", TP.FLOAT, [None] * len(xshape))], [nh.from_array(v, k) for k, v in inits])
    m = h.make_model(g, opset_imports=[h.make_opsetid("", 18)]); m.ir_version = 10
    onnx.checker.check_model(m)
    return run_case(name, m, {"x": x}, expect)


@section
def sec_convtranspose():
    own = dict(kernel_shape=[2, 2], strides=[2, 2], pads=[0, 0, 0, 0], dilations=[1, 1], group=1, output_padding=[0, 0], auto_pad="NOTSET")
    ct_case("ct_model_attrs_small", [1, 8, 5, 7], [8, 4, 2, 2], **own)
    ct_case("ct_model_attrs_real_up1_shape", [1, 1024, 40, 60], [1024, 512, 2, 2], **own)
    ct_case("ct_model_attrs_real_up4_shape", [1, 128, 320, 480], [128, 64, 2, 2], **own)
    ct_case("ct_model_attrs_no_attrs_listed", [1, 6, 4, 4], [6, 3, 2, 2], kernel_shape=[2, 2], strides=[2, 2])
    ct_case("ct_model_attrs_no_bias", [1, 8, 5, 7], [8, 4, 2, 2], bias=False, **own)
    ct_case("ct_model_attrs_batch2", [2, 8, 5, 7], [8, 4, 2, 2], **own)
    ct_case("ct_k3_s2_p1_op1", [1, 4, 6, 5], [4, 3, 3, 3], kernel_shape=[3, 3], strides=[2, 2], pads=[1, 1, 1, 1], output_padding=[1, 1])
    ct_case("ct_k3_s1_default", [1, 4, 6, 5], [4, 3, 3, 3])
    ct_case("ct_k4_s2_p1", [1, 4, 6, 5], [4, 3, 4, 4], kernel_shape=[4, 4], strides=[2, 2], pads=[1, 1, 1, 1])
    ct_case("ct_nonsquare_k_s", [1, 4, 6, 5], [4, 3, 2, 3], kernel_shape=[2, 3], strides=[3, 2], pads=[0, 1, 0, 1])
    ct_case("ct_dilation2", [1, 4, 6, 5], [4, 3, 3, 3], kernel_shape=[3, 3], strides=[2, 2], dilations=[2, 2], pads=[2, 2, 2, 2])
    ct_case("ct_dilation_nonsquare", [1, 4, 6, 5], [4, 3, 3, 2], kernel_shape=[3, 2], strides=[1, 2], dilations=[2, 3])
    ct_case("ct_group2", [1, 4, 6, 5], [4, 3, 2, 2], kernel_shape=[2, 2], strides=[2, 2], group=2)
    ct_case("ct_group4_depthwise", [1, 4, 6, 5], [4, 1, 3, 3], kernel_shape=[3, 3], strides=[2, 2], pads=[1, 1, 1, 1], group=4)
    ct_case("ct_asym_pads", [1, 4, 6, 5], [4, 3, 3, 3], kernel_shape=[3, 3], strides=[2, 2], pads=[1, 0, 0, 2])
    ct_case("ct_asym_pads_op", [1, 4, 6, 5], [4, 3, 3, 3], kernel_shape=[3, 3], strides=[2, 2], pads=[0, 2, 1, 0], output_padding=[1, 0])
    ct_case("ct_auto_pad_VALID", [1, 4, 6, 5], [4, 3, 3, 3], kernel_shape=[3, 3], strides=[2, 2], auto_pad="VALID")
    ct_case("ct_auto_pad_SAME_UPPER", [1, 4, 6, 5], [4, 3, 3, 3], kernel_shape=[3, 3], strides=[2, 2], auto_pad="SAME_UPPER")
    ct_case("ct_auto_pad_SAME_LOWER", [1, 4, 6, 5], [4, 3, 3, 3], kernel_shape=[3, 3], strides=[2, 2], auto_pad="SAME_LOWER")
    ct_case("ct_auto_pad_SAME_UPPER_k2", [1, 4, 6, 5], [4, 3, 2, 2], kernel_shape=[2, 2], strides=[2, 2], auto_pad="SAME_UPPER")
    ct_case("ct_auto_pad_SAME_LOWER_k4", [1, 4, 6, 5], [4, 3, 4, 4], kernel_shape=[4, 4], strides=[3, 3], auto_pad="SAME_LOWER")
    ct_case("ct_output_shape", [1, 4, 6, 5], [4, 3, 3, 3], kernel_shape=[3, 3], strides=[2, 2], output_shape=[12, 10])
    ct_case("ct_output_shape_odd_total", [1, 4, 6, 5], [4, 3, 3, 3], kernel_shape=[3, 3], strides=[2, 2], output_shape=[11, 10])
    ct_case("ct_1x1_input", [1, 4, 1, 1], [4, 3, 2, 2], kernel_shape=[2, 2], strides=[2, 2])
    ct_case("ct_1d", [1, 4, 7], [4, 3, 3], kernel_shape=[3], strides=[2], pads=[1, 1], output_padding=[1])
    ct_case("ct_1d_asym", [1, 4, 7], [4, 3, 3], kernel_shape=[3], strides=[2], pads=[0, 2])
    ct_case("ct_3d", [1, 2, 3, 4, 3], [2, 3, 2, 2, 2], kernel_shape=[2, 2, 2], strides=[2, 2, 2])
    ct_case("ct_3d_pads", [1, 2, 3, 4, 3], [2, 3, 3, 3, 3], kernel_shape=[3, 3, 3], strides=[2, 1, 2], pads=[1, 0, 1, 0, 1, 1])


# =============================================================== InstanceNormalization (Deformable DETR)
def run3(name, nodes, inputs, inits=(), out_rank=3, impl="decomposed"):
    """-> (ort_out, torch_out, generated source). The generated module is the real converter output."""
    ins = {k: v for k, v in inputs.items()}
    m = build(name, nodes, ins, inits, outs=[("y", TP.FLOAT)])
    p, py = convert(name, m)
    so = ort.SessionOptions(); so.intra_op_num_threads = 8
    ref = ort.InferenceSession(p, so, providers=["CPUExecutionProvider"]).run(None, dict(inputs))[0]
    mod, net = load_net(name, py)
    onnx_ops.GRID_SAMPLE_IMPL = impl
    try:
        out = net(*[torch.from_numpy(inputs[k]) for k in mod.Model.INPUTS])[0].numpy()
    finally:
        onnx_ops.GRID_SAMPLE_IMPL = "decomposed"
    return ref, out, open(py).read()


def report(name, ok, msg, src=None, expect=()):
    miss = [t for t in expect if src is not None and t not in src]
    ok = ok and not miss
    print(f"{'OK  ' if ok else 'FAIL'} {name}: {msg}" + (f" | missing in generated code: {miss}" if miss else ""), flush=True)
    return rec(name, ok)


@safe
def in_case(name, xshape, scale=None, bias=None, shift=0.0, scale_x=1.0, eps=9.999999747378752e-06, expect="F.group_norm", tol=TOL):
    c = xshape[1]
    x = (shift + scale_x * rng.standard_normal(xshape)).astype(np.float32)
    s = np.ones(c, np.float32) if scale is None else (1 + 0.3 * rng.standard_normal(c)).astype(np.float32)
    b = np.zeros(c, np.float32) if bias is None else (0.2 * rng.standard_normal(c)).astype(np.float32)
    node = h.make_node("InstanceNormalization", ["x", "s", "b"], ["y"], name="InstanceNormalization_0", epsilon=eps)
    ref, out, src = run3(name, [node], {"x": x}, [("s", s), ("b", b)], out_rank=len(xshape))
    x64 = x.astype(np.float64); ax = tuple(range(2, x.ndim))
    mu = x64.mean(ax, keepdims=True); var = ((x64 - mu) ** 2).mean(ax, keepdims=True)
    sh = (1, c) + (1,) * (x.ndim - 2)
    r64 = (x64 - mu) / np.sqrt(var + eps) * s.reshape(sh) + b.reshape(sh)
    g, msg = cmp_msg(ref, out, tol)
    mx = max(np.abs(r64).max(), 1e-30)
    e_t, e_o = np.abs(out - r64).max() / mx, np.abs(ref - r64).max() / mx
    return report(name, g, f"{msg}; vs fp64: torch rel={e_t:.1e} ORT rel={e_o:.1e}", src, [expect])


@safe
def in_fp64_case(name, xshape, make_x, gate=1e-5):
    """Gate = torch (the generated F.group_norm) vs fp64 numpy; ORT's own error vs fp64 is printed (it is the side allowed to be wrong, see the DDETR logs)."""
    x = make_x().astype(np.float32); c = xshape[1]
    s = np.ones(c, np.float32); b = np.zeros(c, np.float32)
    node = h.make_node("InstanceNormalization", ["x", "s", "b"], ["y"], epsilon=9.999999747378752e-06)
    ref, out, src = run3(name, [node], {"x": x}, [("s", s), ("b", b)], out_rank=len(xshape))
    x64 = x.astype(np.float64); mu = x64.mean(-1, keepdims=True); var = ((x64 - mu) ** 2).mean(-1, keepdims=True)
    r64 = (x64 - mu) / np.sqrt(var + 9.999999747378752e-06)
    mx = np.abs(r64).max(); e_t, e_o = np.abs(out - r64).max() / mx, np.abs(ref - r64).max() / mx
    return report(name, e_t < gate, f"torch vs fp64 rel={e_t:.1e} (gate {gate:g}); ORT vs fp64 rel={e_o:.1e}; ORT-torch rel={np.abs(out - ref).max() / mx:.1e}", src, ["F.group_norm"])


@section
def sec_instnorm():
    for n_ in (134400, 33600, 8400, 2184):
        in_case(f"instnorm_model_1x32x{n_}_ones_zeros", [1, 32, n_])
    in_case("instnorm_model_trained_like_affine", [1, 32, 33600], scale=True, bias=True)
    in_case("instnorm_model_mean_offset_3_scale_2", [1, 32, 8400], shift=3.0, scale_x=2.0, scale=True, bias=True)
    in_case("instnorm_model_tiny_variance_eps_matters", [1, 32, 2184], scale_x=3e-3)
    in_case("instnorm_4d_nchw", [2, 6, 5, 7], scale=True, bias=True)
    in_case("instnorm_5d", [1, 4, 3, 4, 5], scale=True, bias=True)
    in_case("instnorm_batch_3_rank3", [3, 8, 100], scale=True, bias=True, eps=1e-3)
    # constant channels: variance 0, the fp32 rounding of the mean (~2e-7 x 2.5) is divided by sqrt(eps): ORT and torch both ~1e-4 from fp64 (inherent): tol 1e-3
    in_case("instnorm_constant_channel_zero_variance", [1, 32, 100], scale_x=0.0, shift=2.5, scale=True, bias=True, tol=1e-3)
    in_case("instnorm_single_spatial_element", [2, 5, 1], scale=True, bias=True, tol=1e-3)
    for off in (5.0, 50.0, 1000.0):
        in_case(f"instnorm_fp64_ref_offset_{int(off)}", [1, 32, 8400], shift=off, scale=True, bias=True, tol=1e-2 if off > 100 else 1e-4)

    def chan_const_rows(n):
        def f():
            base = rng.standard_normal([1, 32, 8, 1]) * 3
            return (base + 1e-3 * rng.standard_normal([1, 32, 8, n // 8])).reshape(1, 32, n)
        return f
    for off in (0.0, 5.0, 50.0):
        in_fp64_case(f"instnorm_fp64_large_rows_134400_offset_{int(off)}", [1, 32, 134400], lambda off=off: off + rng.standard_normal([1, 32, 134400]))
    in_fp64_case("instnorm_fp64_large_rows_134400_channel_constant_8x16800", [1, 32, 134400], chan_const_rows(134400))
    # the group-norm lowering as exported: Reshape [1,256,H,W] -> [1,32,H*W*8] -> InstanceNormalization -> Reshape back -> Mul/Add per-channel affine
    H_, W_ = 25, 42
    rs = [("s_in", np.array([1, 32, H_ * W_ * 8], np.int64)), ("s_out", np.array([1, 256, H_, W_], np.int64)), ("ones", np.ones(32, np.float32)), ("zeros", np.zeros(32, np.float32)),
          ("gw", (1 + 0.2 * rng.standard_normal([256, 1, 1])).astype(np.float32)), ("gb", (0.1 * rng.standard_normal([256, 1, 1])).astype(np.float32))]
    nodes = [h.make_node("Reshape", ["x", "s_in"], ["a"], allowzero=0), h.make_node("InstanceNormalization", ["a", "ones", "zeros"], ["b"], epsilon=9.999999747378752e-06),
             h.make_node("Reshape", ["b", "s_out"], ["c"], allowzero=0), h.make_node("Mul", ["c", "gw"], ["d"]), h.make_node("Add", ["d", "gb"], ["y"])]
    ref, out, src = run3("groupnorm_lowering_1x256x25x42", nodes, {"x": rng.standard_normal([1, 256, H_, W_]).astype(np.float32)}, rs, out_rank=4)
    g, msg = cmp_msg(ref, out, TOL)
    report("groupnorm_lowering_1x256x25x42", g, msg, src, ["F.group_norm"])
    m = model("in_fp16", [h.make_node("InstanceNormalization", ["x", "w", "b"], ["y"], epsilon=1e-5)], [2, 4, 8],
              [("w", np.ones(4, np.float16)), ("b", np.zeros(4, np.float16))], xdtype=TP.FLOAT16, outs=[h.make_tensor_value_info("y", TP.FLOAT16, [None, None, None])])
    must_reject("instnorm_fp16_rejected", m, "float32", ("InstanceNormalization",))
    m = model("in_rank2", [h.make_node("InstanceNormalization", ["x", "w", "b"], ["y"], epsilon=1e-5)], [2, 4], [("w", np.ones(4, np.float32)), ("b", np.zeros(4, np.float32))])
    must_reject("instnorm_rank2_rejected", m, "rank >= 3", ("InstanceNormalization",))


# =============================================================== GridSample (stock emitter + onnx_ops.grid_sample, unchanged) + attention fragments (Deformable DETR)
def np_grid_sample64(x, grid, align_corners=0):
    """independent fp64 numpy bilinear/zeros reference."""
    x = x.astype(np.float64); grid = grid.astype(np.float64)
    n, c, hh, ww = x.shape; _, ho, wo, _ = grid.shape
    gx, gy = grid[..., 0], grid[..., 1]
    ix = (gx + 1) * 0.5 * (ww - 1) if align_corners else ((gx + 1) * ww - 1) / 2
    iy = (gy + 1) * 0.5 * (hh - 1) if align_corners else ((gy + 1) * hh - 1) / 2
    x0, y0 = np.floor(ix), np.floor(iy)
    out = np.zeros((n, c, ho, wo))
    for dx, dy in ((0, 0), (1, 0), (0, 1), (1, 1)):
        xi, yi = x0 + dx, y0 + dy
        wgt = (1 - np.abs(ix - xi)) * (1 - np.abs(iy - yi))
        valid = (xi >= 0) & (xi <= ww - 1) & (yi >= 0) & (yi <= hh - 1)
        xc, yc = np.clip(xi, 0, ww - 1).astype(np.int64), np.clip(yi, 0, hh - 1).astype(np.int64)
        for b in range(n):
            out[b] += x[b][:, yc[b], xc[b]] * (wgt[b] * valid[b])[None]
    return out


GS_ATTRS = dict(mode="bilinear", padding_mode="zeros", align_corners=0)


@safe
def gs_case(name, xshape, grid, tol=1e-4, impls=("decomposed", "torch"), fp64_gate=True, **attrs):
    a = dict(GS_ATTRS); a.update(attrs)
    x = rng.standard_normal(xshape).astype(np.float32)
    grid = grid.astype(np.float32)
    node = h.make_node("GridSample", ["x", "g"], ["y"], name="GridSample_0", **a)
    r64 = np_grid_sample64(x, grid, a["align_corners"])
    mx = max(np.abs(r64).max(), 1e-30)
    for impl in impls:
        ref, out, src = run3(f"{name}_{impl}", [node], {"x": x, "g": grid}, out_rank=4, impl=impl)
        g, msg = cmp_msg(ref, out, tol)
        e_t, e_o = np.abs(out - r64).max() / mx, np.abs(ref - r64).max() / mx
        right = e_t <= 3 * e_o + 1e-6   # torch's own distance to fp64 must not exceed ORT's by more than 3x
        report(f"{name}_{impl}", g and (right or not fp64_gate), f"{msg}; vs fp64 numpy: torch rel={e_t:.1e} ORT rel={e_o:.1e} (torch err <= 3x ORT err: {right})", src, ["onnx_ops.grid_sample"])


def grid_uniform(n, ho, wo, lo, hi):
    return (lo + (hi - lo) * rng.random([n, ho, wo, 2])).astype(np.float32)


@section
def sec_gridsample():
    gs_case("gridsample_small_inrange", [2, 3, 5, 7], grid_uniform(2, 4, 6, -1.0, 1.0))
    gs_case("gridsample_small_partly_outside", [2, 3, 5, 7], grid_uniform(2, 4, 6, -1.6, 1.6))
    gs_case("gridsample_small_far_outside_1e3", [1, 2, 5, 7], grid_uniform(1, 4, 6, -1e3, 1e3))
    gs_case("gridsample_small_all_outside", [1, 2, 5, 7], grid_uniform(1, 4, 6, 3.0, 9.0))
    hh, ww = 6, 9
    edge = np.array([-1.0, 1.0, -1 + 1 / ww, 1 - 1 / ww, -1 + 1 / hh, 1 - 1 / hh, 0.0, -1 - 1 / ww, 1 + 1 / ww, np.nextafter(np.float32(-1), np.float32(-2)), np.nextafter(np.float32(1), np.float32(2)),
                     np.nextafter(np.float32(-1), np.float32(0)), np.nextafter(np.float32(1), np.float32(0)), -1.0000001, 1.0000001, 0.9999999], np.float32)
    eg = np.stack(np.meshgrid(edge, edge, indexing="ij"), -1).reshape(1, len(edge), len(edge), 2)
    gs_case("gridsample_exact_boundary_coordinates", [1, 4, hh, ww], eg)
    cx = ((np.arange(42) + 0.5) / 42 * 2 - 1).astype(np.float32); cy = ((np.arange(25) + 0.5) / 25 * 2 - 1).astype(np.float32)
    pc = np.stack(np.meshgrid(cx, cy, indexing="xy"), -1).reshape(1, 25, 42, 2)
    gs_case("gridsample_pixel_centres_25x42", [1, 8, 25, 42], pc)
    gs_case("gridsample_integer_and_half_pixel_grid_25x42", [1, 8, 25, 42], np.stack(np.meshgrid(((np.arange(0, 84) * 0.5 + 0.5) / 42 * 2 - 1)[:84], ((np.arange(0, 50) * 0.5 + 0.5) / 25 * 2 - 1)[:50], indexing="xy"), -1)[None])
    gs_case("gridsample_1x1_map", [1, 3, 1, 1], grid_uniform(1, 3, 3, -1.5, 1.5))
    gs_case("gridsample_1xN_map", [1, 3, 1, 8], grid_uniform(1, 3, 3, -1.5, 1.5))
    gs_case("gridsample_align_corners_1_inrange (model uses 0)", [2, 3, 5, 7], grid_uniform(2, 4, 6, -1.0, 1.0), align_corners=1)
    gs_case("gridsample_align_corners_1_partly_outside (model uses 0)", [2, 3, 5, 7], grid_uniform(2, 4, 6, -1.6, 1.6), align_corners=1)
    for (hl, wl) in ((100, 168), (50, 84), (25, 42), (13, 21)):
        gs_case(f"gridsample_model_shape_8x32x{hl}x{wl}_grid_8x22323x4x2_encoder_like", [8, 32, hl, wl], grid_uniform(8, 22323, 4, -1.2, 1.2), impls=("decomposed",))
    gs_case("gridsample_model_shape_8x32x100x168_grid_8x300x4x2_decoder_like_both_impls", [8, 32, 100, 168], grid_uniform(8, 300, 4, -1.2, 1.2))
    gs_case("gridsample_model_shape_8x32x13x21_grid_8x300x4x2_far_outside", [8, 32, 13, 21], grid_uniform(8, 300, 4, -30.0, 30.0))
    gs_case("gridsample_model_shape_8x32x25x42_mostly_outside_like_G1", [8, 32, 25, 42], grid_uniform(8, 5000, 4, -4.0, 4.0))

    def gs_reject(name, **attrs):
        a = dict(GS_ATTRS); a.update(attrs)
        m = build(name, [h.make_node("GridSample", ["x", "g"], ["y"], name="GridSample_0", **a)], {"x": np.zeros([1, 1, 4, 4], np.float32), "g": np.zeros([1, 2, 2, 2], np.float32)})
        return must_reject(name, m, "GridSample", ("mode" if "mode" in attrs else "padding_mode",))
    for nm, kw in (("gridsample_nearest", dict(mode="nearest")), ("gridsample_bicubic", dict(mode="bicubic")), ("gridsample_border", dict(padding_mode="border")),
                   ("gridsample_reflection", dict(padding_mode="reflection"))):
        gs_reject(nm + "_rejected", **kw)


@section
def sec_fragments():
    N = h.make_node
    sp = [("sz", np.array([16800, 4200, 1050, 273], np.int64))]
    nodes = [N("Split", ["x", "sz"], ["a", "b", "c", "d"], axis=1), N("Mul", ["b", "k"], ["b2"]), N("ReduceSum", ["b2", "ax"], ["bs"], keepdims=0), N("ReduceSum", ["d", "ax"], ["ds"], keepdims=0),
             N("Concat", ["bs", "ds"], ["y"], axis=1)]
    ref, out, src = run3("frag_uneven_split_reducesum", nodes, {"x": rng.standard_normal([1, 22323, 8, 32]).astype(np.float32)}, sp + [("ax", np.array([-1], np.int64)), ("k", np.array(0.5, np.float32))], out_rank=3)
    g, msg = cmp_msg(ref, out, TOL)
    report("frag_uneven_split_[16800,4200,1050,273]_axis1_reducesum(-1)", g, msg, src, ["torch.split", "[16800, 4200, 1050, 273]", ".sum(dim=(-1,), keepdim=False)"])
    nodes = [N("Gather", ["x", "i1"], ["a"], axis=3), N("Gather", ["x", "i0"], ["b"], axis=3), N("Concat", ["a", "b"], ["c"], axis=-1), N("Transpose", ["c"], ["y"], perm=[0, 2, 1, 3, 4])]
    ref, out, src = run3("frag_gather_axis3_scalar", nodes, {"x": rng.standard_normal([1, 300, 8, 4, 4, 2]).astype(np.float32)}, [("i1", np.array(1, np.int64)), ("i0", np.array(0, np.int64))], out_rank=5)
    g, msg = cmp_msg(ref, out, TOL)
    report("frag_gather_axis3_scalar_index_on_[1,300,8,4,4,2]", g, msg, src, [".select(3, 1)", ".select(3, 0)"])
    nodes = [N("Slice", ["x", "s0", "e2", "ax"], ["a"]), N("Add", ["a", "lg"], ["a2"]), N("Slice", ["x", "s2", "e4", "ax"], ["b"]), N("Concat", ["a2", "b"], ["c"], axis=-1), N("Sigmoid", ["c"], ["y"])]
    ref, out, src = run3("frag_box_head_tail_slice_concat_sigmoid", nodes, {"x": rng.standard_normal([1, 300, 4]).astype(np.float32)},
                         [("s0", np.array([0], np.int64)), ("e2", np.array([2], np.int64)), ("s2", np.array([2], np.int64)), ("e4", np.array([9223372036854775807], np.int64)), ("ax", np.array([2], np.int64)),
                          ("lg", rng.standard_normal([1, 300, 2]).astype(np.float32))], out_rank=3)
    g, msg = cmp_msg(ref, out, TOL)
    report("frag_box_head_tail_slice[:2]/[2:]_add_concat_sigmoid", g, msg, src, ["[:, :, :2]", "[:, :, 2:]"])

    def msdeform_fragment(name, lq):
        levels = [(100, 168), (50, 84), (25, 42), (13, 21)]
        inits = [("sz", np.array([hh_ * ww_ for hh_, ww_ in levels], np.int64)), ("two", np.array(2.0, np.float32)), ("one", np.array(1.0, np.float32)), ("ax", np.array([-1], np.int64)),
                 ("s_cat", np.array([8, 32, lq, 16], np.int64)), ("s_out", np.array([1, 256, lq], np.int64))]
        nodes = [N("Split", ["value", "sz"], [f"v{k}" for k in range(4)], axis=1), N("Mul", ["loc", "two"], ["l2"]), N("Sub", ["l2", "one"], ["lg"])]
        for k, (hl, wl) in enumerate(levels):
            inits += [(f"s_a{k}", np.array([1, hl * wl, 256], np.int64)), (f"s_b{k}", np.array([8, 32, hl, wl], np.int64)), (f"gi{k}", np.array(k, np.int64)), (f"s_g{k}", np.array([8, lq, 4, 2], np.int64))]
            nodes += [N("Reshape", [f"v{k}", f"s_a{k}"], [f"a{k}"], allowzero=1), N("Transpose", [f"a{k}"], [f"b{k}"], perm=[0, 2, 1]), N("Reshape", [f"b{k}", f"s_b{k}"], [f"c{k}"], allowzero=1),
                      N("Gather", ["lg", f"gi{k}"], [f"d{k}"], axis=3), N("Transpose", [f"d{k}"], [f"e{k}"], perm=[0, 2, 1, 3, 4]), N("Reshape", [f"e{k}", f"s_g{k}"], [f"f{k}"], allowzero=1),
                      N("GridSample", [f"c{k}", f"f{k}"], [f"gs{k}"], mode="bilinear", padding_mode="zeros", align_corners=0), N("Unsqueeze", [f"gs{k}", "uax"], [f"u{k}"])]
        inits.append(("uax", np.array([3], np.int64)))
        nodes += [N("Concat", [f"u{k}" for k in range(4)], ["st"], axis=-2), N("Reshape", ["st", "s_cat"], ["st2"], allowzero=1), N("Mul", ["st2", "w"], ["wm"]),
                  N("ReduceSum", ["wm", "ax"], ["rs"], keepdims=0), N("Reshape", ["rs", "s_out"], ["r2"], allowzero=1), N("Transpose", ["r2"], ["y"], perm=[0, 2, 1])]
        w = rng.random([8, 1, lq, 16]).astype(np.float32); w /= w.sum(-1, keepdims=True)
        ref_pts = rng.random([1, lq, 1, 1, 1, 2]).astype(np.float32)
        loc = (ref_pts + 0.1 * rng.standard_normal([1, lq, 8, 4, 4, 2])).astype(np.float32)
        ins = {"value": rng.standard_normal([1, 22323, 8, 32]).astype(np.float32), "loc": loc}
        inits.append(("w", w))
        ref, out, src = run3(name, nodes, ins, inits, out_rank=3)
        g, msg = cmp_msg(ref, out, TOL)
        outside = float(((loc * 2 - 1 < -1) | (loc * 2 - 1 > 1)).mean())
        return report(name, g, msg + f" ({outside:.1%} of the sampling coordinates outside [-1,1])", src, ["onnx_ops.grid_sample", ".select(3, 3)", "torch.split"])
    msdeform_fragment("frag_msdeform_attention_core_decoder_300_queries", 300)
    msdeform_fragment("frag_msdeform_attention_core_encoder_22323_queries", 22323)

    def mha_case(name, lq, lkv, with_pos=True):
        """nn.MultiheadAttention (8 heads x 32) as exported (MatMul+Add -> Gemm via 2-D Reshape, heads Reshape+Transpose, scaled-q MatMul, Softmax, MatMul, out_proj Gemm transB=1, residual, LayerNormalization)."""
        C, H, D = 256, 8, 32
        w = lambda *s: (rng.standard_normal(s) * 0.1).astype(np.float32)
        inits = [("pos_q", w(lq, 1, C)), ("pos_k", w(lkv, 1, C)), ("wq", w(C, C)), ("bq", w(C)), ("wk", w(C, C)), ("bk", w(C)), ("wv", w(C, C)), ("bv", w(C)),
                 ("wo", w(C, C)), ("bo", w(C)), ("scale", np.array(1 / np.sqrt(D), np.float32)), ("lnw", (1 + 0.1 * rng.standard_normal(C)).astype(np.float32)), ("lnb", w(C)),
                 ("s2q", np.array([lq, C], np.int64)), ("s2k", np.array([lkv, C], np.int64)), ("s3q", np.array([lq, H, D], np.int64)), ("s3k", np.array([lkv, H, D], np.int64)),
                 ("so", np.array([lq, 1, C], np.int64))]
        nodes = [N("Add", ["tgt", "pos_q"], ["qin"]) if with_pos else N("Identity", ["tgt"], ["qin"]),
                 N("Add", ["mem", "pos_k"], ["kin"]) if with_pos else N("Identity", ["mem"], ["kin"]),
                 N("Reshape", ["qin", "s2q"], ["q2"], allowzero=1), N("Reshape", ["kin", "s2k"], ["k2"], allowzero=1), N("Reshape", ["mem", "s2k"], ["v2"], allowzero=1),
                 N("MatMul", ["q2", "wq"], ["q3"]), N("Add", ["q3", "bq"], ["q4"]), N("MatMul", ["k2", "wk"], ["k3"]), N("Add", ["k3", "bk"], ["k4"]),
                 N("MatMul", ["v2", "wv"], ["v3"]), N("Add", ["v3", "bv"], ["v4"]),
                 N("Reshape", ["q4", "s3q"], ["q5"], allowzero=1), N("Transpose", ["q5"], ["q6"], perm=[1, 0, 2]),
                 N("Reshape", ["k4", "s3k"], ["k5"], allowzero=1), N("Transpose", ["k5"], ["k6"], perm=[1, 2, 0]),
                 N("Reshape", ["v4", "s3k"], ["v5"], allowzero=1), N("Transpose", ["v5"], ["v6"], perm=[1, 0, 2]),
                 N("Mul", ["q6", "scale"], ["q7"]), N("MatMul", ["q7", "k6"], ["att"]), N("Softmax", ["att"], ["p"], axis=-1), N("MatMul", ["p", "v6"], ["ctx"]),
                 N("Transpose", ["ctx"], ["ctx2"], perm=[1, 0, 2]), N("Reshape", ["ctx2", "s2q"], ["ctx3"], allowzero=1),
                 N("Gemm", ["ctx3", "wo_t", "bo"], ["o"], alpha=1.0, beta=1.0, transB=1), N("Reshape", ["o", "so"], ["o3"], allowzero=1),
                 N("Add", ["tgt", "o3"], ["r"]), N("LayerNormalization", ["r", "lnw", "lnb"], ["y"], axis=-1, epsilon=9.999999747378752e-06, stash_type=1)]
        d = dict((k, v) for k, v in inits); inits.append(("wo_t", np.ascontiguousarray(d["wo"].T)))
        case(name, nodes, {"tgt": rng.standard_normal([lq, 1, C]).astype(np.float32), "mem": rng.standard_normal([lkv, 1, C]).astype(np.float32)}, inits,
             expect=("F.linear", "torch.softmax", "F.layer_norm", ".permute(1, 2, 0)"))
    mha_case("mha_decoder_self_300", 300, 300)


# =============================================================== NEW: BatchNormalization, Dropout, Pad (needed because the optimizer no longer removes them)
@section
def sec_batchnorm():
    def bn(name, xshape, eps=None, momentum=None, **kw):
        c = xshape[1]
        attrs = {}
        if eps is not None:
            attrs["epsilon"] = eps
        if momentum is not None:
            attrs["momentum"] = momentum
        x = X(*xshape, sc=2.0, sh=0.5)
        inits = [("s", (1 + 0.3 * rng.standard_normal(c)).astype(np.float32)), ("b", (0.2 * rng.standard_normal(c)).astype(np.float32)),
                 ("mu", (0.5 * rng.standard_normal(c)).astype(np.float32)), ("var", (0.5 + rng.random(c)).astype(np.float32))]
        case(name, attr_nodes("BatchNormalization", ["x", "s", "b", "mu", "var"], **attrs), {"x": x}, inits, expect=("F.batch_norm", "training=False"), **kw)
    bn("bn_nchw_default_eps", [2, 6, 5, 7])
    bn("bn_nchw_eps_1e-3", [2, 6, 5, 7], eps=1e-3)
    bn("bn_nchw_eps_0p1_visible", [2, 6, 5, 7], eps=0.1)
    bn("bn_resnet_attrs_eps_1e-5_momentum_0p9", [1, 64, 14, 14], eps=1e-5, momentum=0.9)
    bn("bn_rank2_NC", [4, 6])
    bn("bn_rank3_NCL", [3, 6, 9])
    bn("bn_rank5_NCDHW", [1, 4, 3, 4, 5])
    bn("bn_single_channel_scalar_params", [2, 1, 4, 4])
    bn("bn_optimize_on_also_ok", [2, 6, 5, 7], optimize=True)
    # variance tiny so eps matters: mean/var inputs are tensors
    c = 4
    case("bn_tiny_variance_eps_matters", attr_nodes("BatchNormalization", ["x", "s", "b", "mu", "var"], epsilon=1e-3), {"x": X(2, c, 3, 3)},
         [("s", np.ones(c, np.float32)), ("b", np.zeros(c, np.float32)), ("mu", np.zeros(c, np.float32)), ("var", np.full(c, 1e-6, np.float32))])
    # Conv + BN pair, as classic exports (ResNet-style) deliver it
    w = (0.2 * rng.standard_normal([8, 3, 3, 3])).astype(np.float32)
    inits = [("w", w), ("s", (1 + 0.3 * rng.standard_normal(8)).astype(np.float32)), ("b", (0.2 * rng.standard_normal(8)).astype(np.float32)),
             ("mu", (0.5 * rng.standard_normal(8)).astype(np.float32)), ("var", (0.5 + rng.random(8)).astype(np.float32))]
    nodes = [h.make_node("Conv", ["x", "w"], ["c"], kernel_shape=[3, 3], pads=[1, 1, 1, 1]), h.make_node("BatchNormalization", ["c", "s", "b", "mu", "var"], ["bn"], epsilon=1e-5),
             h.make_node("Relu", ["bn"], ["y"])]
    case("bn_conv_bn_relu_default_mode", nodes, {"x": X(1, 3, 12, 12)}, inits, expect=("F.conv2d",) if OPTIMIZE else ("F.conv2d", "F.batch_norm"))   # --optimize folds BN into the Conv
    case("bn_conv_bn_relu_optimize_mode", nodes, {"x": X(1, 3, 12, 12)}, inits, optimize=True, forbid=("F.batch_norm",))   # the optimizer folds BN into the Conv
    # loud failures
    nodes = attr_nodes("BatchNormalization", ["x", "s", "b", "mu", "var"], ("y", "rm", "rv"), training_mode=1)
    m = build("bn_training", nodes, {"x": X(2, 4, 3, 3)}, [(k, np.ones(4, np.float32)) for k in ("s", "b", "mu", "var")], outs=[("y", TP.FLOAT), ("rm", TP.FLOAT), ("rv", TP.FLOAT)], check=False)
    must_reject("bn_training_mode_1_rejected", m, "training", ("BatchNormalization", "training_mode"))


@section
def sec_dropout():
    x = X(2, 3, 5)
    case("dropout_inference_ratio_attr_none", [h.make_node("Dropout", ["x"], ["d"], name="Dropout_0"), h.make_node("Add", ["d", "one"], ["y"])], {"x": x}, [("one", np.array(1.0, np.float32))],
         exact=True)
    case("dropout_with_seed_and_ratio_input", [h.make_node("Dropout", ["x", "r"], ["d"], seed=7), h.make_node("Mul", ["d", "two"], ["y"])], {"x": x},
         [("r", np.array(0.5, np.float32)), ("two", np.array(2.0, np.float32))], exact=True)
    case("dropout_training_mode_false_input", [h.make_node("Dropout", ["x", "r", "t"], ["d"]), h.make_node("Mul", ["d", "two"], ["y"])], {"x": x},
         [("r", np.array(0.5, np.float32)), ("t", np.array(False)), ("two", np.array(2.0, np.float32))], exact=True)
    case("dropout_is_graph_output_passthrough_chain", [h.make_node("Relu", ["x"], ["r"]), h.make_node("Dropout", ["r"], ["y"])], {"x": x}, exact=True)
    case("dropout_optimize_on_also_ok", [h.make_node("Dropout", ["x"], ["d"]), h.make_node("Add", ["d", "one"], ["y"])], {"x": x}, [("one", np.array(1.0, np.float32))], optimize=True, exact=True)
    m = build("dropout_mask", [h.make_node("Dropout", ["x", "r"], ["y", "mask"], name="Dropout_0")], {"x": x}, [("r", np.array(0.5, np.float32))], outs=[("y", TP.FLOAT), ("mask", TP.BOOL)])
    must_reject("dropout_mask_output_rejected", m, "mask", ("Dropout", "outputs"))
    m = build("dropout_training_true", [h.make_node("Dropout", ["x", "r", "t"], ["y"], name="Dropout_0")], {"x": x}, [("r", np.array(0.5, np.float32)), ("t", np.array(True))])
    must_reject("dropout_training_mode_true_rejected", m, "training_mode", ("Dropout",))


@section
def sec_pad():
    def pad(name, x, pads, mode="constant", value=None, axes=None, expect=("F.pad",), opset=18, **kw):
        if x.dtype == np.int64:
            kw["outs"] = [("y", TP.INT64)]
        inits = [("pads", np.array(pads, np.int64))]
        names = ["x", "pads"]
        if value is not None or axes is not None:
            names.append("cv" if value is not None else "")
            if value is not None:
                inits.append(("cv", np.array(value, x.dtype)))
        if axes is not None:
            names.append("axes"); inits.append(("axes", np.array(axes, np.int64)))
        attrs = {} if mode == "constant" else {"mode": mode}
        return case(name, attr_nodes("Pad", names, **attrs), {"x": x}, inits, opset=opset, expect=expect, exact=True, **kw)
    x2, x3, x4 = X(5, 6), X(2, 5, 6), X(2, 3, 5, 6)
    pad("pad_const_2d_zero", x2, [1, 2, 3, 0])
    pad("pad_const_4d_spatial_conv_style", x4, [0, 0, 1, 2, 0, 0, 3, 1])
    pad("pad_const_value_neg_1p5", x4, [0, 0, 1, 1, 0, 0, 2, 2], value=-1.5)
    pad("pad_const_leading_dims", x4, [1, 2, 0, 0, 0, 1, 0, 0])
    pad("pad_const_negative_crop", x4, [0, 0, -1, 1, 0, 0, 2, -2])
    pad("pad_const_all_negative", x2, [-1, -2, -1, -1])
    pad("pad_const_zero_pads_identity", x2, [0, 0, 0, 0], expect=())
    pad("pad_const_axes_input_opset18", x4, [1, 2, 3, 4], axes=[2, 3])
    pad("pad_const_axes_input_negative_axes", x4, [1, 2, 3, 4], axes=[-2, -1], value=0.25)
    pad("pad_const_axes_unordered", x4, [1, 2, 3, 4], axes=[3, 1])
    pad("pad_const_1d", X(7), [2, 3])
    pad("pad_const_int64_data_value_7", np.arange(12, dtype=np.int64).reshape(3, 4), [1, 1, 2, 0], value=7)
    pad("pad_const_opset13_pads_input", x4, [0, 0, 1, 1, 0, 0, 1, 1], opset=13)
    for mode, tm in (("reflect", "reflect"), ("edge", "replicate")):
        pad(f"pad_{mode}_4d_last2", x4, [0, 0, 2, 1, 0, 0, 1, 2], mode=mode, expect=(f"mode='{tm}'",))
        pad(f"pad_{mode}_3d_last1", x3, [0, 0, 2, 0, 0, 3], mode=mode, expect=(f"mode='{tm}'",))
        pad(f"pad_{mode}_2d_last2_wrapped_view", x2, [1, 2, 2, 1], mode=mode, expect=(f"mode='{tm}'",))
        pad(f"pad_{mode}_2d_last1", x2, [0, 2, 0, 1], mode=mode, expect=(f"mode='{tm}'",))
        pad(f"pad_{mode}_5d_last3", X(1, 2, 4, 5, 6), [0, 0, 1, 2, 1, 0, 0, 1, 2, 1], mode=mode, expect=(f"mode='{tm}'",))
        pad(f"pad_{mode}_4d_last1_only_leading_dims_untouched", x4, [0, 0, 0, 2, 0, 0, 0, 1], mode=mode, expect=(f"mode='{tm}'",))
        pad(f"pad_{mode}_4d_axes_input", x4, [1, 2, 2, 1], mode=mode, axes=[2, 3], expect=(f"mode='{tm}'",))
        pad(f"pad_{mode}_1d", X(9), [3, 2], mode=mode, expect=(f"mode='{tm}'",))
    pad("pad_edge_larger_than_dim", X(2, 3, 4), [0, 0, 6, 0, 0, 5], mode="edge", expect=("replicate",))
    pad("pad_edge_3d_pad_first_dims_too", x3, [1, 2, 1, 0, 1, 3], mode="edge")
    pad("pad_optimize_on_also_ok", x4, [0, 0, 1, 2, 0, 0, 3, 1], optimize=True, expect=())
    # Conv preceded by Pad (padding exported as a separate node)
    w = (0.2 * rng.standard_normal([4, 3, 3, 3])).astype(np.float32)
    nodes = [h.make_node("Pad", ["x", "pads"], ["p"]), h.make_node("Conv", ["p", "w"], ["y"], kernel_shape=[3, 3])]
    case("pad_then_conv", nodes, {"x": X(1, 3, 8, 8)}, [("pads", np.array([0, 0, 1, 1, 0, 0, 1, 1], np.int64)), ("w", w)], tol=TOL, expect=("F.conv2d",) if OPTIMIZE else ("F.pad", "F.conv2d"))   # --optimize folds the Pad into the Conv
    case("pad_then_conv_optimize_mode", nodes, {"x": X(1, 3, 8, 8)}, [("pads", np.array([0, 0, 1, 1, 0, 0, 1, 1], np.int64)), ("w", w)], optimize=True)
    # loud failures
    def rej(name, x, pads, needle, extra, **attrs):
        m = build(name, attr_nodes("Pad", ["x", "pads"], **attrs), {"x": x}, [("pads", np.array(pads, np.int64))])
        return must_reject(name, m, needle, extra)
    rej("pad_wrap_mode_rejected", x4, [0, 0, 1, 1, 0, 0, 1, 1], "mode", ("Pad", "wrap"), mode="wrap")
    rej("pad_reflect_negative_rejected", x4, [0, 0, -1, 1, 0, 0, 1, 1], "pads", ("Pad", "reflect", "negative"), mode="reflect")
    rej("pad_reflect_larger_than_dim_rejected", X(2, 3, 4), [0, 0, 4, 0, 0, 0], "pads", ("Pad", "reflect"), mode="reflect")
    rej("pad_reflect_more_than_3_dims_rejected", X(2, 3, 4, 5, 6), [1, 1, 1, 1, 1, 1, 1, 1, 1, 1], "pads", ("Pad", "last 3 dims"), mode="reflect")
    m = build("pad_runtime_pads", attr_nodes("Pad", ["x", "pads"]), {"x": x2, "pads": np.array([1, 1, 1, 1], np.int64)})
    must_reject("pad_pads_computed_at_run_time_rejected", m, "pads", ("Pad", "run time"))


# =============================================================== NEW: Gelu, Sin, Cos, TopK
@section
def sec_unary():
    for nm, sc in (("small", 1.0), ("pm10", 5.0), ("large_pm100", 50.0)):
        x = X(4, 33, sc=sc)
        case(f"sin_{nm}", attr_nodes("Sin", ["x"]), {"x": x}, expect=("torch.sin",), tol=1e-5)
        case(f"cos_{nm}", attr_nodes("Cos", ["x"]), {"x": x}, expect=("torch.cos",), tol=1e-5)
    case("sin_special_values", attr_nodes("Sin", ["x"]), {"x": np.array([0, -0.0, np.pi, np.pi / 2, 1e-20, -1e-20, 1e4, np.inf, -np.inf, np.nan], np.float32)}, tol=1e-5)
    case("cos_special_values", attr_nodes("Cos", ["x"]), {"x": np.array([0, -0.0, np.pi, np.pi / 2, 1e-20, -1e-20, 1e4, np.inf, -np.inf, np.nan], np.float32)}, tol=1e-5)
    for ap in ("none", "tanh"):
        for nm, sc in (("small", 1.0), ("wide", 6.0)):
            try:
                case(f"gelu_opset20_{ap}_{nm}", attr_nodes("Gelu", ["x"], approximate=ap), {"x": X(8, 65, sc=sc)}, opset=20, expect=("F.gelu",), tol=1e-5)
            except Exception as e:   # recorded as a failure: Gelu is only claimed if onnxsim + ORT + emitter agree
                print(f"FAIL gelu_opset20_{ap}_{nm}: {type(e).__name__}: {str(e)[:200]}"); rec(f"gelu_opset20_{ap}_{nm}", False)
    case("gelu_edge_values", attr_nodes("Gelu", ["x"]), {"x": np.array([-20, -6, -3, -1, -1e-3, 0, 1e-3, 1, 3, 6, 20], np.float32)}, opset=20, tol=1e-5)
    m = build("gelu_bad_approx", attr_nodes("Gelu", ["x"], approximate="fast"), {"x": X(4)}, opset=20, check=False)
    must_reject("gelu_unknown_approximate_rejected", m, "approximate", ("Gelu",))


@section
def sec_topk():
    def topk(name, x, k, axis=-1, largest=1, sorted_=1, opset=18, nout=2, **kw):  # noqa
        nodes = attr_nodes("TopK", ["x", "k"], ("v", "i")[:nout], axis=axis, largest=largest, **({"sorted": sorted_}))
        outs = [("v", TP.FLOAT if x.dtype.kind == "f" else h.np_dtype_to_tensor_dtype(x.dtype)), ("i", TP.INT64)][:nout]
        return case(name, nodes, {"x": x}, [("k", np.array([k], np.int64))], outs=outs, opset=opset, exact=True, expect=("stable=True",), **kw)
    xr = X(3, 20)
    topk("topk_largest_sorted_axis_last", xr, 5)
    topk("topk_smallest_axis_last", xr, 5, largest=0)
    topk("topk_axis0", X(10, 4), 3, axis=0)
    topk("topk_axis1_3d_smallest", X(2, 9, 5), 4, axis=1, largest=0)
    topk("topk_negative_axis", X(2, 9, 5), 2, axis=-2)
    topk("topk_k_equals_dim", xr, 20)
    topk("topk_k1", xr, 1)
    topk("topk_ties_heavy_largest", rng.integers(0, 4, (5, 40)).astype(np.float32), 12)
    topk("topk_ties_heavy_smallest", rng.integers(0, 4, (5, 40)).astype(np.float32), 12, largest=0)
    topk("topk_ties_axis0_largest", rng.integers(0, 3, (30, 6)).astype(np.float32), 10, axis=0)
    topk("topk_all_equal", np.full((3, 16), 2.0, np.float32), 7)
    topk("topk_all_equal_smallest", np.full((3, 16), 2.0, np.float32), 7, largest=0)
    topk("topk_int64_input_ties", rng.integers(-3, 3, (4, 25)).astype(np.int64), 9)
    m = build("topk_sorted0", attr_nodes("TopK", ["x", "k"], ("v", "i"), sorted=0), {"x": xr}, [("k", np.array([5], np.int64))], outs=[("v", TP.FLOAT), ("i", TP.INT64)])
    must_reject("topk_sorted_0_rejected_order_unspecified", m, "sorted", ("TopK",))
    case("topk_indices_only_consumed", [h.make_node("TopK", ["x", "k"], ["v", "i"], axis=-1, largest=1, sorted=1), h.make_node("Cast", ["i"], ["y"], to=TP.FLOAT)],
         {"x": rng.integers(0, 4, (3, 20)).astype(np.float32)}, [("k", np.array([6], np.int64))], exact=True)
    topk("topk_negative_zero_and_zero_ties", np.array([[0.0, -0.0, 0.0, -0.0, 1.0, -1.0]], np.float32), 4)
    m = build("topk_runtime_k", attr_nodes("TopK", ["x", "k"], ("v", "i")), {"x": xr, "k": np.array([3], np.int64)}, outs=[("v", TP.FLOAT), ("i", TP.INT64)])
    must_reject("topk_runtime_k_rejected", m, "K", ("TopK", "run-time"))


# =============================================================== NEW: loud failures and fixes of the stock emitters
@section
def sec_variants():
    # ---------------- Split with num_outputs (opset 18): ceil(dim/n) chunks, smaller last chunk
    def split(name, shape, axis, n_out, num_outputs=True, sizes=None, opset=18):
        x = X(*shape)
        outs = tuple(f"y{i}" for i in range(n_out))
        inits = []
        names = ["x"]
        attrs = {"axis": axis}
        if sizes is not None:
            inits.append(("sz", np.array(sizes, np.int64))); names.append("sz")
        elif num_outputs:
            attrs["num_outputs"] = n_out
        case(name, [h.make_node("Split", names, list(outs), name="Split_0", **attrs)], {"x": x}, inits, outs=[(o, TP.FLOAT) for o in outs], opset=opset, exact=True,
             expect=("torch.split",) if n_out > 1 else ())
    split("split_num_outputs_even_8_by_4", (2, 8, 3), 1, 4)
    split("split_num_outputs_uneven_7_by_2_is_4_3", (2, 7, 3), 1, 2)
    split("split_num_outputs_uneven_7_by_3_is_3_3_1", (2, 7, 3), 1, 3)
    split("split_num_outputs_uneven_8_by_3_is_3_3_2", (2, 8, 3), 1, 3)
    split("split_num_outputs_uneven_10_by_4_is_3_3_3_1", (10, 3), 0, 4)
    split("split_num_outputs_uneven_5_by_3_is_2_2_1", (3, 5), -1, 3)
    split("split_num_outputs_7_by_7_is_all_ones", (7, 2), 0, 7)
    split("split_num_outputs_1", (3, 4), 1, 1)
    split("split_num_outputs_absent_split_input_uneven_opset18", (2, 7, 3), 1, 3, num_outputs=False, sizes=[2, 4, 1])
    split("split_split_input_opset13", (2, 7, 3), 1, 2, num_outputs=False, sizes=[3, 4], opset=13)
    split("split_no_attrs_no_input_equal_default_opset13", (2, 8, 3), 1, 4, num_outputs=False, opset=13)
    m = build("split_5_into_4", [h.make_node("Split", ["x"], ["a", "b", "c", "d"], name="Split_0", axis=0, num_outputs=4)], {"x": X(5, 2)}, outs=[(k, TP.FLOAT) for k in "abcd"], check=False)
    try:
        so = ort.SessionOptions(); so.log_severity_level = 4
        ort.InferenceSession(m.SerializeToString(), so, providers=["CPUExecutionProvider"]).run(None, {"x": X(5, 2)})
        print("NOTE split_5_into_4: ORT accepts (not expected)")
    except Exception as e:
        must_reject("split_5_into_4_chunk_math_negative_last_rejected", m, "num_outputs", ("Split", "ceil"))
    # ---------------- Transpose without perm: reverse axes
    for nm, shp in (("rank2", (3, 4)), ("rank3", (2, 3, 4)), ("rank4", (2, 3, 4, 5)), ("rank5", (2, 1, 3, 4, 2))):
        case(f"transpose_no_perm_{nm}", attr_nodes("Transpose", ["x"]), {"x": X(*shp)}, exact=True, expect=(".permute(",))
    case("transpose_explicit_perm", attr_nodes("Transpose", ["x"], perm=[2, 0, 1]), {"x": X(2, 3, 4)}, exact=True)
    # ---------------- Conv 1-D / 2-D / 3-D (Conv1d used to break at run time) and rejected variants
    def conv(name, xshape, wshape, bias=True, **attrs):
        w = (0.3 * rng.standard_normal(wshape)).astype(np.float32)
        inits = [("w", w)] + ([("bb", rng.standard_normal(wshape[0]).astype(np.float32))] if bias else [])
        return case(name, attr_nodes("Conv", ["x", "w"] + (["bb"] if bias else []), **attrs), {"x": X(*xshape)}, inits, expect=(f"F.conv{len(xshape) - 2}d",))
    conv("conv1d_plain", [1, 2, 9], [3, 2, 3])
    conv("conv1d_stride_pad_dil_group", [2, 4, 12], [6, 2, 3], strides=[2], pads=[2, 2], dilations=[2], group=2)
    conv("conv2d_model_like_7x7_s2_p3", [1, 3, 20, 20], [8, 3, 7, 7], kernel_shape=[7, 7], strides=[2, 2], pads=[3, 3, 3, 3], dilations=[1, 1], group=1, auto_pad="NOTSET")
    conv("conv2d_1x1_s2", [1, 4, 9, 9], [6, 4, 1, 1], kernel_shape=[1, 1], strides=[2, 2])
    conv("conv2d_dilation2_group2_nonsquare_pads", [1, 4, 9, 11], [4, 2, 3, 3], dilations=[2, 2], pads=[2, 1, 2, 1], group=2)
    conv("conv2d_depthwise_no_bias", [1, 4, 9, 9], [4, 1, 3, 3], bias=False, group=4, pads=[1, 1, 1, 1])
    conv("conv3d_plain", [1, 2, 5, 6, 5], [3, 2, 3, 3, 3], pads=[1, 1, 1, 1, 1, 1], strides=[1, 2, 1])
    def conv_rej(name, xshape, wshape, needle, extra, **attrs):
        m = build(name, attr_nodes("Conv", ["x", "w"], **attrs), {"x": X(*xshape)}, [("w", X(*wshape))])
        return must_reject(name, m, needle, extra)
    conv_rej("conv_auto_pad_same_upper_rejected", [1, 2, 9, 9], [3, 2, 3, 3], "auto_pad", ("Conv", "SAME_UPPER", "Conv_0"), auto_pad="SAME_UPPER", strides=[2, 2])
    conv_rej("conv_auto_pad_same_lower_rejected", [1, 2, 9, 9], [3, 2, 3, 3], "auto_pad", ("Conv", "SAME_LOWER"), auto_pad="SAME_LOWER")
    conv_rej("conv_auto_pad_valid_rejected", [1, 2, 9, 9], [3, 2, 3, 3], "auto_pad", ("Conv", "VALID"), auto_pad="VALID")
    conv_rej("conv_asymmetric_pads_rejected", [1, 2, 9, 9], [3, 2, 3, 3], "pads", ("Conv", "asymmetric", "[0, 0, 1, 1]"), pads=[0, 0, 1, 1])
    conv_rej("conv1d_asymmetric_pads_rejected", [1, 2, 9], [3, 2, 3], "pads", ("Conv", "asymmetric"), pads=[0, 2])
    # ---------------- MaxPool
    def pool(name, xshape, **attrs):
        nd = len(xshape) - 2
        return case(name, attr_nodes("MaxPool", ["x"], **attrs), {"x": X(*xshape)}, expect=(f"F.max_pool{nd}d",), exact=True)
    pool("maxpool_resnet_3x3_s2_p1", [1, 3, 15, 15], kernel_shape=[3, 3], strides=[2, 2], pads=[1, 1, 1, 1], dilations=[1, 1], ceil_mode=0, storage_order=0, auto_pad="NOTSET")
    pool("maxpool_yolo_1x5_pads_0_2", [1, 2, 9, 9], kernel_shape=[1, 5], pads=[0, 2, 0, 2])
    pool("maxpool_ceil_mode_1", [1, 2, 10, 10], kernel_shape=[3, 3], strides=[2, 2], ceil_mode=1)
    pool("maxpool_ceil_mode_1_with_pads", [1, 2, 11, 11], kernel_shape=[3, 3], strides=[2, 2], pads=[1, 1, 1, 1], ceil_mode=1)
    pool("maxpool_1d", [2, 3, 11], kernel_shape=[3], strides=[2], pads=[1, 1])
    pool("maxpool_3d", [1, 2, 6, 7, 6], kernel_shape=[2, 3, 2], strides=[2, 2, 1])
    def pool_rej(name, needle, extra, xshape=(1, 2, 9, 9), outs=("y",), **attrs):
        m = build(name, attr_nodes("MaxPool", ["x"], outs, **attrs), {"x": X(*xshape)}, outs=[(o, TP.INT64 if o == "idx" else TP.FLOAT) for o in outs])
        return must_reject(name, m, needle, extra)
    pool_rej("maxpool_auto_pad_same_upper_rejected", "auto_pad", ("MaxPool", "SAME_UPPER"), kernel_shape=[3, 3], auto_pad="SAME_UPPER", strides=[2, 2])
    pool_rej("maxpool_dilations_2_rejected", "dilations", ("MaxPool", "[2, 2]"), kernel_shape=[3, 3], dilations=[2, 2])
    pool_rej("maxpool_asymmetric_pads_rejected", "pads", ("MaxPool", "asymmetric"), kernel_shape=[3, 3], pads=[0, 0, 1, 1])
    pool_rej("maxpool_indices_output_rejected", "outputs", ("MaxPool", "Indices"), outs=("y", "idx"), kernel_shape=[2, 2])
    pool_rej("maxpool_storage_order_1_rejected", "storage_order", ("MaxPool",), kernel_shape=[2, 2], storage_order=1)
    pool_rej("maxpool_pad_larger_than_half_kernel_rejected", "pads", ("MaxPool", "kernel"), kernel_shape=[2, 2], pads=[2, 2, 2, 2])
    # ---------------- Gemm
    def gemm(name, a_shape, w_shape, bias_shape, **attrs):
        inits = [("w", X(*w_shape))] + ([("c", X(*bias_shape))] if bias_shape is not None else [])
        return case(name, attr_nodes("Gemm", ["x", "w"] + (["c"] if bias_shape is not None else []), **attrs), {"x": X(*a_shape)}, inits, expect=("F.linear",))
    gemm("gemm_transB1_bias1d", (5, 8), (6, 8), (6,), transB=1)
    gemm("gemm_transB0_bias1d_derived_transposed_weight", (5, 8), (8, 6), (6,))
    gemm("gemm_no_bias", (5, 8), (6, 8), None, transB=1)
    def gemm_rej(name, needle, extra, bias_shape=(6,), a_shape=(5, 8), w_shape=(6, 8), **attrs):
        inits = [("w", X(*w_shape))] + ([("c", X(*bias_shape))] if bias_shape is not None else [])
        m = build(name, attr_nodes("Gemm", ["x", "w"] + (["c"] if bias_shape is not None else []), **attrs), {"x": X(*a_shape)}, inits)
        return must_reject(name, m, needle, extra)
    gemm_rej("gemm_transA_rejected", "transA", ("Gemm", "transA"), a_shape=(8, 5), transA=1, transB=1)
    gemm_rej("gemm_alpha_rejected", "alpha", ("Gemm", "2.0"), alpha=2.0, transB=1)
    gemm_rej("gemm_beta_rejected", "beta", ("Gemm", "0.5"), beta=0.5, transB=1)
    gemm_rej("gemm_bias_2d_rejected", "C (bias)", ("Gemm", "1-D"), bias_shape=(5, 6), transB=1)
    gemm_rej("gemm_bias_scalar_rejected", "C (bias)", ("Gemm", "1-D"), bias_shape=(1,), transB=1)
    # ---------------- Reshape allowzero
    x = X(2, 3, 4)
    case("reshape_allowzero0_zero_copies_dim", attr_nodes("Reshape", ["x", "s"], allowzero=0), {"x": x}, [("s", np.array([0, -1], np.int64))], exact=True)
    case("reshape_allowzero1_no_zero_in_shape_harmless", attr_nodes("Reshape", ["x", "s"], allowzero=1), {"x": x}, [("s", np.array([6, -1], np.int64))], exact=True)
    m = build("reshape_allowzero1_zero", attr_nodes("Reshape", ["x", "s"], allowzero=1), {"x": np.zeros((0, 3), np.float32)}, [("s", np.array([0, 3], np.int64))])
    must_reject("reshape_allowzero1_with_zero_in_shape_rejected", m, "allowzero", ("Reshape", "[0, 3]"))
    # ---------------- Reduce*
    for op, fn in (("ReduceMean", "mean"), ("ReduceSum", "sum"), ("ReduceMax", "amax"), ("ReduceMin", "amin")):
        case(f"{op.lower()}_axes_input_keepdims1", attr_nodes(op, ["x", "ax"], keepdims=1), {"x": X(2, 3, 4)}, [("ax", np.array([1], np.int64))], expect=(f".{fn}(dim=",))
        case(f"{op.lower()}_axes_input_two_axes_keepdims0", attr_nodes(op, ["x", "ax"], keepdims=0), {"x": X(2, 3, 4)}, [("ax", np.array([0, -1], np.int64))])
        case(f"{op.lower()}_no_axes_reduces_all_keepdims1", attr_nodes(op, ["x"], keepdims=1), {"x": X(2, 3, 4)})
        case(f"{op.lower()}_no_axes_reduces_all_keepdims0", attr_nodes(op, ["x"], keepdims=0), {"x": X(2, 3, 4)})
        case(f"{op.lower()}_empty_axes_tensor_noop0_reduces_all", attr_nodes(op, ["x", "ax"], keepdims=1), {"x": X(2, 3, 4)}, [("ax", np.array([], np.int64))])
        m = build(f"{op}_noop", attr_nodes(op, ["x", "ax"], noop_with_empty_axes=1), {"x": X(2, 3, 4)}, [("ax", np.array([], np.int64))])
        must_reject(f"{op.lower()}_noop_with_empty_axes_1_rejected", m, "noop_with_empty_axes", (op,))
    case("reducemean_noop1_with_axes_given_is_fine", attr_nodes("ReduceMean", ["x", "ax"], noop_with_empty_axes=1), {"x": X(2, 3, 4)}, [("ax", np.array([2], np.int64))])
    # ---------------- ArgMin
    case("argmin_plain", attr_nodes("ArgMin", ["x"], axis=1, keepdims=0), {"x": X(3, 5, 2)}, outs=[("y", TP.INT64)], exact=True)
    m = build("argmin_last", attr_nodes("ArgMin", ["x"], select_last_index=1), {"x": X(3, 5)}, outs=[("y", TP.INT64)])
    must_reject("argmin_select_last_index_rejected", m, "select_last_index", ("ArgMin",))
    # ---------------- Shape start/end (opset 15), Cast dtypes. Folding off so the node itself is emitted
    for st, en in ((None, None), (1, 3), (-2, None), (0, -1)):
        attrs = {k: v for k, v in (("start", st), ("end", en)) if v is not None}
        case(f"shape_start_{st}_end_{en}", [h.make_node("Shape", ["x"], ["s"], **attrs), h.make_node("Add", ["s", "z"], ["t"]), h.make_node("Cast", ["t"], ["y"], to=TP.FLOAT)],
             {"x": X(2, 3, 4, 5)}, [("z", np.array(0, np.int64))], opset=18, fold=False, exact=True)
    for to, nm in ((TP.UINT8, "uint8"), (TP.INT8, "int8"), (TP.INT16, "int16"), (TP.INT32, "int32"), (TP.INT64, "int64"), (TP.BOOL, "bool"), (TP.FLOAT16, "float16"), (TP.DOUBLE, "float64")):
        xin = np.abs(X(3, 5, sc=40.0)) if nm == "uint8" else X(3, 5, sc=20.0)
        case(f"cast_to_{nm}", attr_nodes("Cast", ["x"], to=to), {"x": xin}, outs=[("y", to)], exact=True, expect=(f"torch.{nm}",))
    m = build("cast_saturate0", attr_nodes("Cast", ["x"], to=TP.FLOAT, saturate=0), {"x": X(3)}, opset=19, check=False)
    must_reject("cast_saturate_0_rejected_generic_guard", m, "saturate", ("Cast",))


@section
def sec_guard():
    # generic attribute guard: an attribute the emitter does not read must raise, never be dropped
    def emit_only(name, m, needles):
        """run the Emitter directly (no onnxsim, which would itself reject an attribute it does not know): errors must name node, op, attribute."""
        em = o2t.Emitter(m)
        for i in m.graph.input:
            em.names[i.name] = o2t.ident(i.name)
        em.emit()
        txt = em.gap_report(name)
        ok = bool(em.errors) and all(x in txt for x in needles)
        print(f"{'OK  ' if ok else 'FAIL'} {name}: {txt.splitlines()[-1][:220] if em.errors else 'NOT rejected'}")
        return rec(name, ok)
    m = build("softmax_extra_attr", [h.make_node("Softmax", ["x"], ["y"], name="Softmax_0", axis=-1, foo=3)], {"x": X(2, 3)})
    emit_only("guard_unknown_attribute_on_softmax", m, ("Softmax", "Softmax_0", "foo", "not read"))
    m = build("conv_extra_attr", [h.make_node("Conv", ["x", "w"], ["y"], name="Conv_0", kernel_shape=[3, 3], bar=1)], {"x": X(1, 2, 6, 6)}, [("w", X(3, 2, 3, 3))])
    emit_only("guard_unknown_attribute_on_conv", m, ("Conv", "Conv_0", "bar"))
    m = build("resize_axes_attr", [h.make_node("Resize", ["x", "", "", "sizes"], ["y"], name="Resize_0", mode="nearest", axes=[2, 3])], {"x": X(1, 1, 4, 4)},
              [("sizes", np.array([8, 8], np.int64))], check=False)
    must_reject("guard_resize_axes_attribute", m, "axes", ("Resize",))
    m = build("maxpool_storage", [h.make_node("MaxPool", ["x"], ["y"], name="MaxPool_0", kernel_shape=[2, 2], storage_order=1)], {"x": X(1, 1, 4, 4)})
    must_reject("guard_default_ignorable_attr_non_default", m, "storage_order", ("MaxPool", "default 0"))
    # table coverage: every op_<Type> has an ATTRS row and vice versa (so the guard covers every emitter)
    ops = {k[3:] for k in dir(o2t.Emitter) if k.startswith("op_")}
    miss, extra = sorted(ops - set(o2t.ATTRS)), sorted(set(o2t.ATTRS) - ops)
    rec("guard_attrs_table_covers_every_emitter", not miss and not extra)
    print(f"{'OK  ' if not miss and not extra else 'FAIL'} guard_attrs_table_covers_every_emitter: {len(ops)} emitters; emitters without an ATTRS row {miss}; ATTRS rows without emitter {extra}")


# =============================================================== fuse_layernorm (decomposed LayerNorm) and native LayerNormalization are not double-handled
@section
def sec_fuse_ln():
    C = 16
    def decomposed(prefix, x, eps, axes_as_input):
        ax_in = [f"{prefix}ax"] if axes_as_input else []
        ax_attr = {} if axes_as_input else {"axes": [-1]}
        return [h.make_node("ReduceMean", [x] + ax_in, [f"{prefix}mean"], keepdims=1, **ax_attr), h.make_node("Sub", [x, f"{prefix}mean"], [f"{prefix}d"]),
                h.make_node("Pow", [f"{prefix}d", f"{prefix}two"], [f"{prefix}sq"]), h.make_node("ReduceMean", [f"{prefix}sq"] + ax_in, [f"{prefix}var"], keepdims=1, **ax_attr),
                h.make_node("Add", [f"{prefix}var", f"{prefix}eps"], [f"{prefix}ve"]), h.make_node("Sqrt", [f"{prefix}ve"], [f"{prefix}sd"]),
                h.make_node("Div", [f"{prefix}d", f"{prefix}sd"], [f"{prefix}n"])]
    def inits(prefix, eps, axes_as_input):
        r = [(f"{prefix}two", np.array(2.0, np.float32)), (f"{prefix}eps", np.array(eps, np.float32))]
        return r + ([(f"{prefix}ax", np.array([-1], np.int64))] if axes_as_input else [])
    for opset, axes_in in ((16, False), (18, True)):
        eps = 1e-5
        g_, b_ = (1 + 0.3 * rng.standard_normal(C)).astype(np.float32), (0.2 * rng.standard_normal(C)).astype(np.float32)
        nodes = decomposed("a_", "x", eps, axes_in) + [h.make_node("Mul", ["a_n", "g"], ["m"]), h.make_node("Add", ["m", "b"], ["y"])]
        case(f"fuse_ln_decomposed_opset{opset}_gamma_beta", nodes, {"x": X(2, 5, C, sh=0.5)}, inits("a_", eps, axes_in) + [("g", g_), ("b", b_)], opset=opset, expect=("F.layer_norm",),
             forbid=("torch.sqrt",))
        case(f"fuse_ln_decomposed_opset{opset}_no_affine", decomposed("a_", "x", eps, axes_in) + [h.make_node("Identity", ["a_n"], ["y"])], {"x": X(2, 5, C)}, inits("a_", eps, axes_in), opset=opset,
             expect=("F.layer_norm",))
    # pattern with an extra consumer of d must NOT fuse (and must still be right)
    nodes = decomposed("a_", "x", 1e-5, True) + [h.make_node("Add", ["a_n", "a_d"], ["y"])]
    case("fuse_ln_not_fused_when_d_has_extra_user", nodes, {"x": X(2, 5, C)}, inits("a_", 1e-5, True), expect=("torch.sqrt",), forbid=("F.layer_norm",))
    # native LayerNormalization + a decomposed one in the same graph: each handled once
    nodes = ([h.make_node("LayerNormalization", ["x", "w", "bb"], ["n1"], axis=-1, epsilon=1e-5)] + decomposed("c_", "n1", 1e-5, True)
             + [h.make_node("Mul", ["c_n", "g"], ["m"]), h.make_node("Add", ["m", "b"], ["y"])])
    w_ = (1 + 0.2 * rng.standard_normal(C)).astype(np.float32)
    mm = build("ln_native_plus_decomposed", nodes, {"x": X(2, 5, C)}, inits("c_", 1e-5, True) + [("w", w_), ("bb", w_ * 0.1), ("g", g_), ("b", b_)])
    p, py = convert("ln_native_plus_decomposed", mm)
    src = open(py).read()
    nfn = src.count("F.layer_norm(")
    so = ort.SessionOptions(); so.intra_op_num_threads = 4
    xin = X(2, 5, C)
    ref = ort.InferenceSession(p, so, providers=["CPUExecutionProvider"]).run(None, {"x": xin})[0]
    mod, net = load_net("ln_native_plus_decomposed", py)
    out = net(torch.from_numpy(xin))[0].numpy()
    g_ok, msg = cmp_msg(ref, out, TOL)
    ok = g_ok and nfn == 2
    print(f"{'OK  ' if ok else 'FAIL'} ln_native_plus_decomposed_each_handled_once: {msg}; F.layer_norm calls {nfn} (expected 2)")
    rec("ln_native_plus_decomposed_each_handled_once", ok)


# =============================================================== --scan report and departures file
@section
def sec_scan():
    # a graph with several gaps at once: the scan and the normal run must list ALL of them, not the first
    nodes = [h.make_node("Neg", ["x"], ["a"], name="Neg_0"), h.make_node("Abs", ["a"], ["b"], name="Abs_0"), h.make_node("Abs", ["b"], ["b2"], name="Abs_1"),
             h.make_node("Conv", ["b2", "w"], ["c"], name="Conv_same", auto_pad="SAME_UPPER", kernel_shape=[3, 3]),
             h.make_node("Conv", ["c", "w2"], ["d"], name="Conv_asym", pads=[0, 0, 1, 1]),
             h.make_node("MaxPool", ["d"], ["e"], name="MaxPool_dil", kernel_shape=[2, 2], dilations=[2, 2]),
             h.make_node("Softmax", ["e"], ["y"], name="Softmax_ok", axis=1)]
    m = build("scan_gaps", nodes, {"x": X(1, 2, 12, 12)}, [("w", X(2, 2, 3, 3)), ("w2", X(2, 2, 3, 3))], check=False)
    p = os.path.join(work, "scan_gaps.onnx"); onnx.save(m, p)
    text, nbad = o2t.scan(p, "scan_gaps.onnx")
    print(text)
    want = ["MISSING EMITTERS (2 op types, 3 nodes)", "Neg: 1 node(s)", "Abs: 2 node(s)", "'Abs_0'", "'Abs_1'", "UNSUPPORTED VARIANTS (3 kinds, 3 nodes)",
            "auto_pad = 'SAME_UPPER'", "pads = [0, 0, 1, 1]", "dilations = [2, 2]", "op histogram:", "custom domains: none"]
    miss = [w for w in want if w not in text]
    ok = not miss and nbad == 6
    print(f"{'OK  ' if ok else 'FAIL'} scan_lists_all_gaps: nodes with gaps {nbad} (expected 6); missing from report {miss}")
    rec("scan_lists_all_gaps", ok)
    try:
        o2t.generate(p, os.path.join(work, "scan_gaps.py"), os.path.join(work, "scan_gaps.weights.pt"), "scan_gaps.onnx")
        ok = False
        msg = "(no error)"
    except o2t.ConversionError as e:
        msg = str(e)
        miss = [w for w in want[:-2] if w not in msg]
        ok = not miss and "--scan" in msg and "--optimize" in msg
        msg = f"missing {miss}"
    print(f"{'OK  ' if ok else 'FAIL'} normal_run_prints_full_gap_list_and_hints_scan_optimize: {msg}")
    rec("normal_run_prints_full_gap_list_and_hints_scan_optimize", ok)
    # scan of a clean graph: exit nonzero only if something is missing
    m2 = build("scan_clean", attr_nodes("Relu", ["x"]), {"x": X(2, 3)})
    p2 = os.path.join(work, "scan_clean.onnx"); onnx.save(m2, p2)
    text, nbad = o2t.scan(p2, "scan_clean.onnx")
    ok = nbad == 0 and "none" in text
    print(f"{'OK  ' if ok else 'FAIL'} scan_clean_graph_has_no_gaps: nbad={nbad}")
    rec("scan_clean_graph_has_no_gaps", ok)
    # custom domain op
    g3 = h.make_graph([h.make_node("Gelu", ["x"], ["y"], domain="com.example")], "scan_custom", [h.make_tensor_value_info("x", TP.FLOAT, [2, 3])],
                      [h.make_tensor_value_info("y", TP.FLOAT, [2, 3])])
    m3 = h.make_model(g3, opset_imports=[h.make_opsetid("", 18), h.make_opsetid("com.example", 1)]); m3.ir_version = 10
    p3 = os.path.join(work, "scan_custom.onnx"); onnx.save(m3, p3)
    text, nbad = o2t.scan(p3, "scan_custom.onnx")
    ok = nbad >= 1 and "com.example:Gelu" in text
    print(f"{'OK  ' if ok else 'FAIL'} scan_reports_custom_domains: nbad={nbad}")
    rec("scan_reports_custom_domains", ok)


@section
def sec_departures():
    # Gemm with an [in,out] constant weight needs a derived transposed copy; Conv + BN + Pad + Dropout histogram; flags statement; weights keys
    w = X(8, 6)
    nodes = [h.make_node("Dropout", ["x"], ["d"]), h.make_node("Gemm", ["d", "w", "c"], ["y"], transB=0)]
    m = build("dep_gemm", nodes, {"x": X(4, 8)}, [("w", w), ("c", X(6))])
    p = os.path.join(work, "dep_gemm.onnx"); onnx.save(m, p)
    py = os.path.join(work, "dep_gemm.py")
    dpath = os.path.join(work, "dep_gemm_departures.txt")
    if os.path.exists(dpath):
        os.remove(dpath)
    em, _ = o2t.generate(p, py, py[:-3] + ".weights.pt", "dep_gemm.onnx", departures_path=dpath)
    txt = open(dpath).read()
    keys = set(torch.load(py[:-3] + ".weights.pt", weights_only=True))
    src = open(py).read()
    want = ["graph rewrites (optimizer) OFF (default)", "constant folding ON", "Dropout 1->1", "w.T: transposed copy of initializer", "ONNX initializers no longer present under their name: 0 of 2",
            "anonymous", "weights.pt: 2 tensors; 1 keys are delivered ONNX initializers, byte for byte; 1 are derived"]
    miss = [x for x in want if x not in txt]
    ok = not miss and keys == {"c", "w.T"} and "DERIVED_WEIGHTS" in src and "'w.T'" in src
    print(f"{'OK  ' if ok else 'FAIL'} departures_file_and_weight_keys_exact: missing {miss}; weights.pt keys {sorted(keys)}")
    rec("departures_file_and_weight_keys_exact", ok)
    em2, _ = o2t.generate(p, py, py[:-3] + ".weights.pt", "dep_gemm.onnx", optimize=True, fold=False, departures_path=dpath)
    ok = "Dropout 1->0*" in em2.departures and "optimizer) ON (--optimize)" in em2.departures and "constant folding OFF (--no-fold)" in em2.departures and "perform_optimization=True, constant_folding=False" in em2.departures
    print(f"{'OK  ' if ok else 'FAIL'} departures_state_flags_optimize_nofold")
    rec("departures_state_flags_optimize_nofold", ok)
    # every simplify call goes through run_simplify with perform_optimization=False by default (also the refold after a rewrite)
    calls = []
    real = o2t.simplify
    def spy(model, **kw):
        calls.append(kw); return real(model, **kw)
    o2t.simplify = spy
    try:
        o2t.generate(p, py, py[:-3] + ".weights.pt", "dep_gemm.onnx")
        rw = os.path.join(work, "rw.py")
        open(rw, "w").write("def rewrite(model):\n    return 1\n")
        o2t.generate(p, py, py[:-3] + ".weights.pt", "dep_gemm.onnx", rewrites=o2t.load_rewrites([rw]))
        calls_def = list(calls)
        calls.clear()
        o2t.generate(p, py, py[:-3] + ".weights.pt", "dep_gemm.onnx", rewrites=o2t.load_rewrites([rw]), optimize=True, fold=False)
        calls_opt = list(calls)
    finally:
        o2t.simplify = real
    ok = (len(calls_def) == 3 and all(c["perform_optimization"] is False and c["skip_constant_folding"] is False for c in calls_def)
          and len(calls_opt) == 2 and calls_opt[0]["perform_optimization"] is True and calls_opt[1]["perform_optimization"] is False
          and all(c["skip_constant_folding"] is True for c in calls_opt))
    print(f"{'OK  ' if ok else 'FAIL'} every_simplify_call_follows_flags: default calls {[(c['perform_optimization'], c['skip_constant_folding']) for c in calls_def]}; "
          f"--optimize --no-fold calls {[(c['perform_optimization'], c['skip_constant_folding']) for c in calls_opt]} (perform_optimization, skip_constant_folding)")
    rec("every_simplify_call_follows_flags", ok)


# =============================================================== negative controls
def _patch(obj, name, fn):
    old = obj.__dict__[name] if name in obj.__dict__ else getattr(obj, name)
    setattr(obj, name, fn)
    return lambda: setattr(obj, name, old)


def ctl_ln():
    orig = o2t.Emitter.op_LayerNormalization
    return _patch(o2t.Emitter, "op_LayerNormalization", lambda self, n, a: orig(self, n, {**a, "epsilon": 1e-5}))
def ctl_instnorm():
    orig = o2t.Emitter.op_InstanceNormalization
    return _patch(o2t.Emitter, "op_InstanceNormalization", lambda self, n, a: orig(self, n, {**a, "epsilon": float(a.get("epsilon", 1e-5)) * 1000}))
def ctl_resize_linear():
    orig = onnx_ops.resize_linear
    return _patch(onnx_ops, "resize_linear", lambda x, axes, out_sizes, scales, coord="half_pixel": orig(x, axes, out_sizes, scales, "asymmetric" if coord == "half_pixel" else "half_pixel"))
def ctl_resize_nearest():
    orig = o2t.Emitter.resize_nearest_index
    return _patch(o2t.Emitter, "resize_nearest_index", staticmethod(lambda n_in, n_out, scale, coord, near: orig(n_in, n_out, scale, coord, "ceil" if near == "floor" else "floor")))
def ctl_gridsample():
    orig = o2t.Emitter.op_GridSample
    return _patch(o2t.Emitter, "op_GridSample", lambda self, n, a: orig(self, n, {**a, "align_corners": 1 - int(a.get("align_corners", 0))}))
def ctl_convtranspose():
    orig = o2t.Emitter.op_ConvTranspose
    return _patch(o2t.Emitter, "op_ConvTranspose", lambda self, n, a: orig(self, n, {k: v for k, v in a.items() if k != "dilations"}))
def ctl_batchnorm():
    orig = o2t.Emitter.op_BatchNormalization
    return _patch(o2t.Emitter, "op_BatchNormalization", lambda self, n, a: orig(self, n, {**a, "epsilon": float(a.get("epsilon", 1e-5)) * 1000}))
def ctl_dropout():
    return _patch(o2t.Emitter, "op_Dropout", lambda self, n, a: self.out(n, f"{self.ref(n.input[0])} * 0.9"))
def ctl_pad():
    orig = o2t.Emitter.op_Pad
    def bad(self, n, a):
        n2 = onnx.NodeProto(); n2.CopyFrom(n)
        if len(n2.input) > 1 and n2.input[1] in self.consts:   # swap begin/end of the pads
            p = self.consts[n2.input[1]].copy(); k = len(p) // 2
            self.consts[n2.input[1]] = np.concatenate([p[k:], p[:k]])
        return orig(self, n2, a)
    return _patch(o2t.Emitter, "op_Pad", bad)
def ctl_split():   # the OLD stock bug: equal chunks dim // n (7 into 2 -> [3, 3])
    def bad(self, n, a):
        if "split" not in a and not (len(n.input) > 1 and n.input[1]) and len(n.output) > 1:
            x = self.ref(n.input[0]); ax = a.get("axis", 0); dim = self.shape[n.input[0]][ax]
            names = [o2t.ident(o) for o in n.output]
            self.lines.append(f"{', '.join(names)} = torch.split({x}, {[dim // len(n.output)] * len(n.output)}, dim={ax})")
            for o, nm in zip(n.output, names):
                self.names[o] = nm
            return
        return orig(self, n, a)
    orig = o2t.Emitter.op_Split
    return _patch(o2t.Emitter, "op_Split", bad)
def ctl_transpose():
    orig = o2t.Emitter.op_Transpose
    return _patch(o2t.Emitter, "op_Transpose", lambda self, n, a: orig(self, n, {**a, "perm": list(a["perm"])}) if "perm" in a else self.out(n, f"{self.ref(n.input[0])}"))
def ctl_erf():
    return _patch(o2t.Emitter, "op_Erf", lambda self, n, a: self.out(n, f"torch.tanh({self.ref(n.input[0])})"))
def ctl_topk():   # wrong direction
    orig = o2t.Emitter.op_TopK
    return _patch(o2t.Emitter, "op_TopK", lambda self, n, a: orig(self, n, {**a, "largest": 1 - int(a.get("largest", 1))}))
def ctl_guard():   # attribute guard disabled: the unknown-attribute cases must stop being rejected
    return _patch(o2t.Emitter, "check_attrs", lambda self, n, a: None)
def ctl_conv_autopad():   # emitter ignores auto_pad: the loud failure cases must fail (not be rejected)
    orig = o2t.Emitter.op_Conv
    return _patch(o2t.Emitter, "op_Conv", lambda self, n, a: orig(self, n, {**a, "auto_pad": b"NOTSET"}))
def ctl_gelu():
    orig = o2t.Emitter.op_Gelu
    return _patch(o2t.Emitter, "op_Gelu", lambda self, n, a: orig(self, n, {**a, "approximate": "tanh" if a.get("approximate", b"none") in ("none", b"none") else "none"}))
def ctl_fuse_ln():   # fusion disabled: a decomposed LayerNorm is no longer fused (expect F.layer_norm in generated code fails)
    return _patch(o2t, "fuse_layernorm", lambda g, consts: 0)


CONTROLS = {"layernormalization": (ctl_ln, ["layernorm"]), "instancenorm": (ctl_instnorm, ["instnorm"]), "resize_linear": (ctl_resize_linear, ["resize"]),
            "resize_nearest": (ctl_resize_nearest, ["resize"]), "gridsample": (ctl_gridsample, ["gridsample"]), "convtranspose": (ctl_convtranspose, ["convtranspose"]),
            "batchnorm": (ctl_batchnorm, ["batchnorm"]), "dropout": (ctl_dropout, ["dropout"]), "pad": (ctl_pad, ["pad"]), "split_old_bug": (ctl_split, ["variants"]),
            "transpose_default": (ctl_transpose, ["variants"]), "erf": (ctl_erf, ["erf"]), "topk_direction": (ctl_topk, ["topk"]),
            "attribute_guard_off": (ctl_guard, ["guard"]), "conv_auto_pad_ignored": (ctl_conv_autopad, ["variants"]), "gelu_approx_swapped": (ctl_gelu, ["unary"]),
            "fuse_layernorm_off": (ctl_fuse_ln, ["fuse_ln"])}


def run_sections(names):
    for nm in names:
        SECTION[0] = nm
        print(f"=== section {nm}", flush=True)
        try:
            SECTIONS[nm]()
        except Exception as e:   # a crashing section is a failure, never a silent skip
            import traceback; traceback.print_exc(limit=3)
            rec(f"{nm}: section crashed: {type(e).__name__}", False)


def main():
    order = list(SECTIONS)
    if NEG:
        names = list(CONTROLS) if NEG == "all" else NEG.split(",")
        allgood = True
        for nm in names:
            patch, secs = CONTROLS[nm]
            restore = patch()
            n0 = len(RES)
            buf = io.StringIO()
            try:
                with contextlib.redirect_stdout(buf):
                    run_sections(secs)
            finally:
                restore()
            fails = [c for _, c, ok in RES[n0:] if not ok]
            good = len(fails) > 0
            allgood &= good
            print(f"NEGATIVE CONTROL {nm}: {len(RES) - n0} cases run in {secs}, {len(fails)} FAILED ({'as intended' if good else 'NOT DETECTED: the harness is blind to this break'})"
                  + (f"; e.g. {fails[:3]}" if fails else ""), flush=True)
        print("NEGATIVE CONTROLS ALL DETECTED" if allgood else "SOME NEGATIVE CONTROLS NOT DETECTED")
        return 0 if allgood else 1
    names = [s for s in order if ONLY is None or s in ONLY]
    run_sections(names)
    bysec = {}
    for s, c, ok in RES:
        bysec.setdefault(s, [0, 0])[0 if ok else 1] += 1
    print("SUMMARY by section (pass/fail): " + ", ".join(f"{s} {p}/{f}" for s, (p, f) in bysec.items()))
    npass, nfail = sum(1 for *_, ok in RES if ok), sum(1 for *_, ok in RES if not ok)
    print(f"CASES: {len(RES)} total, {npass} passed, {nfail} failed  (flags: optimize={OPTIMIZE}, fold={FOLD})")
    print("ALL OK" if nfail == 0 else "SOME FAILED: " + ", ".join(c for _, c, ok in RES if not ok))
    return 0 if nfail == 0 else 1


if __name__ == "__main__":
    sys.exit(main())
