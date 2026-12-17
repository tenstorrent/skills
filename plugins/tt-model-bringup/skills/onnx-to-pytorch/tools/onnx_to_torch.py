"""Generate plain-PyTorch source code from an ONNX graph (onnxsim shape inference + constant folding first).

usage:
  onnx_to_torch.py [flags] SRC_ROOT DST_ROOT [relpath ...]      generate DST_ROOT/<rel>.py + .weights.pt (+ departures.txt)
  onnx_to_torch.py --scan [flags] SRC_ROOT [relpath ...]        no generation: list ALL gaps, exit status 1 if any

flags
  --scan          prepare the graph exactly like a normal run, then try every node with the real emitters and print ALL
                  missing emitters and ALL unsupported attribute variants (op, count, example node names, the attribute and
                  value that is the problem), an op histogram and the custom domains. Exit status 1 if anything is missing.
                  A normal run prints the same gap list before it stops.
  --optimize      let onnxsim run its graph REWRITES (onnx-optimizer: BatchNorm/Pad folding into Conv, MatMul+Add -> Gemm,
                  Dropout removal, ...). This was the default of the earlier tools. DEFAULT NOW: rewrites OFF
                  (perform_optimization=False in every onnxsim call); shape inference + constant folding stay ON.
  --no-fold       additionally skip onnxsim constant folding (strict one-ONNX-node-one-line mapping).
  --rewrite F.py  load a model-specific graph rewrite (a module defining `rewrite(model) -> int`) and apply it after
                  `prepare`; repeatable, applied in order. The re-simplification after a rewrite follows the flags above.
                  No rewrite is applied by default, so data-dependent ops (NonZero, GatherND, ...) stay dynamic.

For each SRC_ROOT/<rel>.onnx writes DST_ROOT/<rel>.py (an nn.Module whose forward is one torch call per ONNX node),
DST_ROOT/<rel>.weights.pt (a state_dict keyed by the ONNX initializer names, except the derived tensors the generated
file lists in DERIVED_WEIGHTS) and DST_ROOT/departures.txt (what differs from the delivered graph). The generated code
imports only torch and onnx_ops.py.
"""
import keyword
import os
import re
import sys

import numpy as np
import onnx
from onnx import numpy_helper
from onnxsim import simplify

TARGET_OPSET = 16
INLINE_MAX = 64  # int constants up to this size are written into the code

TORCH_DTYPE = {1: "torch.float32", 2: "torch.uint8", 3: "torch.int8", 5: "torch.int16", 6: "torch.int32",
               7: "torch.int64", 9: "torch.bool", 10: "torch.float16", 11: "torch.float64", 16: "torch.bfloat16"}
INT_TYPES = {2, 3, 4, 5, 6, 7, 12, 13}


class Unsupported(NotImplementedError):
    """An op variant the emitter does not reproduce exactly. Always names node, op, attribute and value."""

    def __init__(self, node, attr, value, reason):
        self.op, self.node_name, self.attr, self.value, self.reason = node.op_type, node.name, attr, value, reason
        super().__init__(f"node '{node.name}' ({node.op_type}): attribute/input {attr}={value!r}: {reason}")


class MissingEmitter(Unsupported):
    def __init__(self, node):
        self.op, self.node_name, self.attr, self.value = node.op_type, node.name, None, None
        self.reason = f"no emitter op_{node.op_type} in onnx_to_torch.py"
        NotImplementedError.__init__(self, f"no emitter for {node.op_type} (node '{node.name}')")


class ConversionError(RuntimeError):
    """Raised with the full gap report when any node cannot be emitted."""


def dec(v, default=None):
    if v is None:
        return default
    return v.decode() if isinstance(v, bytes) else v


def attrs_of(n):
    return {a.name: onnx.helper.get_attribute_value(a) for a in n.attribute}


# ---------------------------------------------------------------- graph prep

SIMPLIFY_LOG = []  # (stage, perform_optimization, constant_folding) of every simplify call of the current run
NOTES = []         # warnings of the current run (printed and written to departures.txt)


def run_simplify(model, stage, optimize, fold):
    """The ONLY place onnxsim is called. optimize=False -> perform_optimization=False (no graph rewrites);
    fold=False -> skip_constant_folding=True. Shape inference is always on."""
    SIMPLIFY_LOG.append((stage, bool(optimize), bool(fold)))
    return simplify(model, perform_optimization=bool(optimize), skip_constant_folding=not fold)


def custom_domains(model):
    return sorted({(n.domain, n.op_type) for n in model.graph.node if n.domain not in ("", "ai.onnx")})


def prepare(model, optimize=False, fold=True, strict=True):
    """Standard GridSample, opset >= 16, onnxsim shape inference (+ constant folding unless fold=False; + graph
    rewrites only if optimize=True)."""
    for n in model.graph.node:
        if n.domain == "com.microsoft" and n.op_type == "GridSample":
            n.domain = ""
    bad = sorted({n.op_type for n in model.graph.node if n.domain not in ("", "ai.onnx")})
    if bad and strict:
        raise RuntimeError(f"unhandled custom ops: {bad} (domains: {sorted({d for d, _ in custom_domains(model)})})")
    for o in list(model.opset_import):
        if o.domain == "com.microsoft":
            model.opset_import.remove(o)
        elif o.domain in ("", "ai.onnx"):
            if o.version < TARGET_OPSET:
                NOTES.append(f"WARNING: ONNX opset {o.version} < {TARGET_OPSET}: the opset label is raised WITHOUT converting the graph; "
                             f"semantics that changed between these opsets (Softmax axis default, Split/Reduce*/Squeeze axes as attributes) are not converted")
            o.version = max(o.version, TARGET_OPSET)
    try:
        model, ok = run_simplify(model, "initial", optimize, fold)
    except RuntimeError as e:
        if not optimize:
            raise
        # onnx-optimizer fusion pass crashes on some decoders: retry without rewrites, and SAY SO
        NOTES.append(f"WARNING: onnxsim optimizer crashed ({str(e)[:120]}); retried with graph rewrites OFF")
        model, ok = run_simplify(model, "fallback", False, fold)
    if not ok:
        raise RuntimeError("onnxsim check failed")
    return model


def remove_dead_nodes(g):
    live = {o.name for o in g.output}
    keep = []
    for n in reversed(list(g.node)):
        if any(o in live for o in n.output):
            keep.append(n)
            live.update(n.input)
    removed = len(g.node) - len(keep)
    del g.node[:]
    g.node.extend(reversed(keep))
    return removed


def fuse_layernorm(g, consts):
    """Replace the exported (decomposed) LayerNorm with a LayerNorm node. Native LayerNormalization nodes are never
    touched (they have their own emitter), so nothing is handled twice.

    mean=ReduceMean(x,-1); d=x-mean; v=ReduceMean(d*d,-1); y=d/sqrt(v+eps)  [; y=y*gamma; y=y+beta]
    ReduceMean axes may be an attribute (opset < 18) or a constant input (opset 18).
    """
    prod = {o: n for n in g.node for o in n.output}
    users = {}
    for n in g.node:
        for i in n.input:
            users.setdefault(i, []).append(n)
    attr = attrs_of
    only = lambda v, op: len(users.get(v, [])) == 1 and users[v][0].op_type == op

    def last_axis_mean(rm):
        ax = attr(rm).get("axes")
        if ax is None and len(rm.input) > 1 and rm.input[1] in consts:
            ax = [int(v) for v in np.asarray(consts[rm.input[1]]).reshape(-1)]
        return ax == [-1] and attr(rm).get("keepdims", 1) == 1

    graph_outs = {o.name for o in g.output}
    dead, new = set(), {}
    fused = 0
    for div in g.node:
        if div.op_type != "Div":
            continue
        d, s = div.input
        sub, sq = prod.get(d), prod.get(s)
        if not (sub and sq and sub.op_type == "Sub" and sq.op_type == "Sqrt"):
            continue
        add_eps = prod.get(sq.input[0])
        if not (add_eps and add_eps.op_type == "Add" and add_eps.input[1] in consts):
            continue
        rm2 = prod.get(add_eps.input[0])
        if not (rm2 and rm2.op_type == "ReduceMean" and last_axis_mean(rm2)):
            continue
        pw = prod.get(rm2.input[0])
        if not (pw and pw.op_type == "Pow" and pw.input[0] == d and pw.input[1] in consts
                and float(consts[pw.input[1]]) == 2.0):
            continue
        x, mean = sub.input
        rm1 = prod.get(mean)
        if not (rm1 and rm1.op_type == "ReduceMean" and rm1.input[0] == x and last_axis_mean(rm1)):
            continue
        chain = [rm1, sub, pw, rm2, add_eps, sq, div]
        inner = [mean, d, pw.output[0], rm2.output[0], add_eps.output[0], s]
        if any(v in graph_outs for v in inner) or len(users[d]) != 2 or not all(
                len(users.get(v, [])) == 1 for v in inner if v != d):
            continue
        out, gamma, beta = div.output[0], "", ""
        if only(out, "Mul") and users[out][0].input[1] in consts and out not in graph_outs:
            mul = users[out][0]
            gamma, out = mul.input[1], mul.output[0]
            chain.append(mul)
            if only(out, "Add") and users[out][0].input[1] in consts and out not in graph_outs:
                add = users[out][0]
                beta, out = add.input[1], add.output[0]
                chain.append(add)
        eps = float(np.asarray(consts[add_eps.input[1]]).reshape(-1)[0])
        ln = onnx.helper.make_node("LayerNorm", [x, gamma, beta], [out], name=f"LayerNorm_{fused}", epsilon=eps)
        dead.update(id(n) for n in chain)
        new[id(div)] = ln
        fused += 1
    nodes = []
    for n in g.node:
        if id(n) in new:
            nodes.append(new[id(n)])
        elif id(n) not in dead:
            nodes.append(n)
    # keep topological order: LayerNorm sits where its Div was, which is
    # after all of its inputs and before any user of the Mul/Add it absorbed
    del g.node[:]
    g.node.extend(nodes)
    return fused


# ---------------------------------------------------------------- attribute table

# op -> {attribute: None | default}.  None: the emitter reads the attribute and validates its value.
# A default value: the emitter ignores the attribute, which is exact only at that value; anything else raises Unsupported.
# Attributes not listed for an op raise Unsupported (generic guard in Emitter.emit_node): a new ONNX version attribute can
# never be silently dropped. Ops without an entry here are caught by tools/check_emitters.py (table coverage case).
ATTRS = {
    "Add": {}, "Sub": {}, "Mul": {}, "Div": {}, "Pow": {}, "Max": {}, "MatMul": {}, "Relu": {}, "Sigmoid": {}, "Sqrt": {},
    "Log": {}, "Identity": {}, "Greater": {}, "Less": {}, "Equal": {}, "GreaterOrEqual": {}, "LessOrEqual": {}, "Not": {},
    "And": {}, "Where": {}, "Erf": {}, "Sin": {}, "Cos": {}, "Clip": {}, "Tile": {}, "Expand": {}, "NonZero": {}, "Range": {},
    "Softmax": {"axis": None},
    "Cast": {"to": None, "saturate": 1},
    "Conv": {"auto_pad": None, "dilations": None, "group": None, "kernel_shape": None, "pads": None, "strides": None},
    "ConvTranspose": {"auto_pad": None, "dilations": None, "group": None, "kernel_shape": None, "output_padding": None,
                      "output_shape": None, "pads": None, "strides": None},
    "MaxPool": {"auto_pad": None, "ceil_mode": None, "dilations": None, "kernel_shape": None, "pads": None,
                "storage_order": 0, "strides": None},
    "Gemm": {"alpha": None, "beta": None, "transA": None, "transB": None},
    "LayerNorm": {"epsilon": None},
    "LayerNormalization": {"axis": None, "epsilon": None, "stash_type": 1},
    "InstanceNormalization": {"epsilon": None},
    "BatchNormalization": {"epsilon": None, "momentum": None, "training_mode": None},
    "Dropout": {"seed": None},
    "Transpose": {"perm": None}, "Reshape": {"allowzero": None}, "Flatten": {"axis": None},
    "Unsqueeze": {"axes": None}, "Squeeze": {"axes": None}, "Slice": {}, "Gather": {"axis": None}, "Concat": {"axis": None},
    "Split": {"axis": None, "num_outputs": None, "split": None},
    "ReduceMean": {"axes": None, "keepdims": None, "noop_with_empty_axes": None},
    "ReduceSum": {"axes": None, "keepdims": None, "noop_with_empty_axes": None},
    "ReduceMax": {"axes": None, "keepdims": None, "noop_with_empty_axes": None},
    "ReduceMin": {"axes": None, "keepdims": None, "noop_with_empty_axes": None},
    "ArgMin": {"axis": None, "keepdims": None, "select_last_index": None},
    "Shape": {"start": None, "end": None}, "ConstantOfShape": {"value": None},
    "GatherND": {"batch_dims": None}, "ScatterND": {"reduction": "none"},
    "GridSample": {"mode": None, "padding_mode": None, "align_corners": None},
    "Resize": {"antialias": None, "axes": None, "coordinate_transformation_mode": None, "cubic_coeff_a": -0.75,
               "exclude_outside": None, "extrapolation_value": 0.0, "keep_aspect_ratio_policy": None, "mode": None,
               "nearest_mode": None},
    "Pad": {"mode": None},
    "Gelu": {"approximate": None},
    "TopK": {"axis": None, "largest": None, "sorted": None},
}


# ---------------------------------------------------------------- emitter

def ident(name, prefix="v_"):
    s = re.sub(r"\W", "_", name)
    if not s or s[0].isdigit() or keyword.iskeyword(s):
        s = prefix + s
    return s


def constant_value(n):
    """numpy value of an ONNX Constant node (all attribute forms)."""
    for a in n.attribute:
        if a.name == "value":
            return numpy_helper.to_array(a.t)
        if a.name == "value_float":
            return np.array(a.f, np.float32)
        if a.name == "value_floats":
            return np.array(list(a.floats), np.float32)
        if a.name == "value_int":
            return np.array(a.i, np.int64)
        if a.name == "value_ints":
            return np.array(list(a.ints), np.int64)
    raise Unsupported(n, "value", "<sparse/string constant>", "Constant form not handled")


class Emitter:
    def __init__(self, model):
        g = model.graph
        self.g = g
        self.consts = {i.name: numpy_helper.to_array(i) for i in g.initializer}
        for n in g.node:
            if n.op_type == "Constant":
                self.consts[n.output[0]] = constant_value(n)
        self.shape, self.dtype = {}, {}
        for v in list(g.input) + list(g.value_info) + list(g.output):
            t = v.type.tensor_type
            self.dtype[v.name] = t.elem_type
            if t.HasField("shape"):
                self.shape[v.name] = [d.dim_value if d.HasField("dim_value") else None for d in t.shape.dim]
        for k, a in self.consts.items():
            self.shape[k] = list(a.shape)
            self.dtype[k] = onnx.helper.np_dtype_to_tensor_dtype(a.dtype)
        self.ln_fused = fuse_layernorm(g, self.consts)
        self.names = {}  # onnx value -> python expr
        self.buffers = {}  # attr name -> (onnx name, np array, key)
        self.derived = {}  # attr name -> why the stored tensor is not the ONNX initializer itself
        self.lines = []
        self.used = set()
        self.errors = []  # (node, exception)
        self.poisoned = set()
        self.notes = []
        self.allowzero_harmless = 0

    # -- value helpers
    def static(self, v):
        s = self.shape.get(v)
        return s is not None and all(d is not None for d in s)

    def rank(self, v):
        s = self.shape.get(v)
        return None if s is None else len(s)

    def is_int(self, v):
        return self.dtype.get(v) in INT_TYPES

    def const(self, v):
        return self.consts.get(v)

    def buffer(self, v, array=None, suffix="", why=None):
        key = (v, suffix)
        for attr, (onnx_name, arr, k) in self.buffers.items():
            if k == key:
                return f"self.{attr}"
        attr = ident(v + suffix, "c_")
        base, i = attr, 1
        while attr in self.buffers:
            attr = f"{base}_{i}"; i += 1
        self.buffers[attr] = (v + suffix, self.consts[v] if array is None else array, key)
        if array is not None or suffix:
            self.derived[attr] = why or f"derived from {v!r} (suffix {suffix!r})"
        return f"self.{attr}"

    def ref(self, v):
        """Expression for an input tensor value (a size-1 constant becomes a Python scalar)."""
        if v in self.names:
            return self.names[v]
        c = self.const(v)
        if c is not None:
            if c.size == 1 and c.ndim <= 1 and c.dtype != np.bool_:
                return self.scalar(c)
            return self.buffer(v)
        raise KeyError(v)

    def tref(self, v):
        """Expression for an input that must stay a tensor (constants always become buffers)."""
        if v in self.names:
            return self.names[v]
        if v in self.consts:
            return self.buffer(v)
        raise KeyError(v)

    @staticmethod
    def scalar(c):
        x = np.asarray(c).reshape(-1)[0]
        if np.issubdtype(x.dtype, np.floating):
            if np.isinf(x):
                return "float('inf')" if x > 0 else "-float('inf')"
            if np.isnan(x):
                return "float('nan')"
            return repr(float(x))
        return repr(int(x))

    def ints(self, v):
        c = self.const(v)
        return None if c is None else [int(x) for x in np.asarray(c).reshape(-1)]

    def out(self, n, expr, k=0):
        name = ident(n.output[k])
        self.lines.append(f"{name} = {expr}")
        self.names[n.output[k]] = name
        return name

    def emit_scalar_operand(self, v, other):
        """Scalars stay Python numbers only when broadcasting can't change the rank."""
        c = self.const(v)
        if c is not None and c.size == 1 and c.ndim <= 1 and c.dtype != np.bool_:
            r = self.rank(other)
            if c.ndim == 0 or (r is not None and r >= 1):
                return self.scalar(c)
        return self.buffer(v) if v in self.consts else self.ref(v)

    # -- loud failures
    def unsup(self, n, attr, value, reason):
        raise Unsupported(n, attr, value, reason)

    def need(self, cond, n, attr, value, reason):
        if not cond:
            raise Unsupported(n, attr, value, reason)

    def check_attrs(self, n, a):
        table = ATTRS.get(n.op_type)
        if table is None:
            raise Unsupported(n, "<attribute table>", None, f"op {n.op_type} has no entry in ATTRS (converter bug)")
        for k, v in a.items():
            if k not in table:
                raise Unsupported(n, k, dec(v), f"this converter does not read attribute '{k}' of {n.op_type}; it would be silently ignored")
            d = table[k]
            if d is not None and dec(v) != d:
                raise Unsupported(n, k, dec(v), f"ignored by this converter, exact only for the default {d!r}")

    # -- main
    def emit_node(self, n):
        if n.domain not in ("", "ai.onnx"):
            raise Unsupported(n, "domain", n.domain, "custom-domain op: not a standard ONNX op, so it has no emitter (map it to a standard op in prepare() or write a helper + emitter)")
        fn = getattr(self, "op_" + n.op_type, None)
        if fn is None:
            raise MissingEmitter(n)
        a = attrs_of(n)
        self.check_attrs(n, a)
        self.used.add(n.op_type)
        fn(n, a)

    def emit(self):
        """Emit every node. A node that cannot be emitted is recorded in self.errors (its outputs get placeholder names so the
        walk continues and ALL gaps are found); the caller decides whether to stop (generation) or only report (--scan)."""
        for n in self.g.node:
            if n.op_type == "Constant":
                continue
            mark = len(self.lines)
            try:
                self.emit_node(n)
            except Exception as e:  # noqa: BLE001 - collected and reported with node/op/attribute
                del self.lines[mark:]
                if not isinstance(e, Unsupported) and any(i in self.poisoned for i in n.input):
                    pass  # follow-on failure of a node whose input never got emitted: not a separate gap
                else:
                    self.errors.append((n, e))
                for o in n.output:
                    if o:
                        self.names.setdefault(o, ident(o))
                        self.poisoned.add(o)
        return self.errors

    def gap_report(self, rel, optimize=None):
        """All missing emitters and unsupported variants of this graph."""
        if not self.errors:
            return f"GAPS {rel}: none (every live node has an emitter and a supported variant)"
        miss, var, internal = {}, {}, {}
        for n, e in self.errors:
            if isinstance(e, MissingEmitter):
                miss.setdefault(n.op_type, []).append(n)
            elif isinstance(e, Unsupported):
                var.setdefault((n.op_type, e.attr, repr(e.value), e.reason), []).append(n)
            else:
                internal.setdefault((n.op_type, type(e).__name__, str(e)[:160]), []).append(n)
        ex = lambda ns: ", ".join(repr(x.name) for x in ns[:4]) + (f", ... (+{len(ns) - 4})" if len(ns) > 4 else "")
        out = [f"GAPS {rel}: {len(self.errors)} of {len(self.g.node)} nodes cannot be emitted"]
        if miss:
            out.append(f"  MISSING EMITTERS ({len(miss)} op types, {sum(map(len, miss.values()))} nodes):")
            for op, ns in sorted(miss.items()):
                at = {k: dec(v) for k, v in attrs_of(ns[0]).items()}
                out.append(f"    {op}: {len(ns)} node(s), e.g. {ex(ns)}; attributes of the first: {at}")
        if var:
            out.append(f"  UNSUPPORTED VARIANTS ({len(var)} kinds, {sum(map(len, var.values()))} nodes):")
            for (op, attr, val, why), ns in sorted(var.items(), key=str):
                out.append(f"    {op}: {len(ns)} node(s), e.g. {ex(ns)}; attribute/input {attr} = {val}: {why}")
        if internal:
            out.append(f"  EMITTER ERRORS ({len(internal)} kinds, {sum(map(len, internal.values()))} nodes; probably an unusual variant):")
            for (op, tname, msg), ns in sorted(internal.items()):
                out.append(f"    {op}: {len(ns)} node(s), e.g. {ex(ns)}; {tname}: {msg}")
        if miss and optimize is False:
            out.append("  NOTE: onnxsim graph rewrites are OFF (default), so ops the optimizer used to remove or fuse "
                       "(BatchNormalization, Pad, Dropout, ...) must have their own emitter. This list is complete for this graph "
                       "(run with --scan to see it without generating). The old behaviour is available with --optimize "
                       "(rewrites on); it hides some of these ops but also renames/rewrites the graph.")
        return "\n".join(out)

    # -- ops
    def binary(self, n, fmt):
        a, b = n.input
        x = self.emit_scalar_operand(a, b) if a in self.consts else self.ref(a)
        y = self.emit_scalar_operand(b, a) if b in self.consts else self.ref(b)
        self.out(n, fmt.format(x, y))

    def op_Add(self, n, a): self.binary(n, "{} + {}")
    def op_Sub(self, n, a): self.binary(n, "{} - {}")
    def op_Mul(self, n, a): self.binary(n, "{} * {}")

    def op_Div(self, n, a):
        if self.is_int(n.output[0]):
            self.binary(n, "torch.div({}, {}, rounding_mode='trunc')")
        else:
            self.binary(n, "{} / {}")

    def op_Pow(self, n, a):
        e = self.const(n.input[1])
        x = self.ref(n.input[0])
        if e is not None and e.size == 1 and float(e) == 2.0:
            self.out(n, f"{x} * {x}")
        else:
            self.binary(n, "torch.pow({}, {})")

    def op_Max(self, n, a):
        expr = self.ref(n.input[0])
        for v in n.input[1:]:
            expr = f"torch.maximum({expr}, {self.ref(v)})"
        self.out(n, expr)

    def op_MatMul(self, n, a): self.out(n, f"torch.matmul({self.ref(n.input[0])}, {self.ref(n.input[1])})")
    def op_Relu(self, n, a): self.out(n, f"torch.relu({self.ref(n.input[0])})")
    def op_Sigmoid(self, n, a): self.out(n, f"torch.sigmoid({self.ref(n.input[0])})")
    def op_Sqrt(self, n, a): self.out(n, f"torch.sqrt({self.ref(n.input[0])})")
    def op_Log(self, n, a): self.out(n, f"torch.log({self.ref(n.input[0])})")
    def op_Sin(self, n, a): self.out(n, f"torch.sin({self.ref(n.input[0])})")
    def op_Cos(self, n, a): self.out(n, f"torch.cos({self.ref(n.input[0])})")
    def op_Softmax(self, n, a): self.out(n, f"torch.softmax({self.ref(n.input[0])}, dim={a.get('axis', -1)})")
    def op_Identity(self, n, a): self.names[n.output[0]] = self.ref(n.input[0])

    # Erf -> torch.erf (exact GELU is Div sqrt2, Erf, Add 1, Mul x, Mul 0.5 in the exported graph).
    def op_Erf(self, n, a): self.out(n, f"torch.erf({self.ref(n.input[0])})")

    def op_Gelu(self, n, a):
        ap = dec(a.get("approximate"), "none")
        self.need(ap in ("none", "tanh"), n, "approximate", ap, "only 'none' and 'tanh' exist in ONNX Gelu")
        self.out(n, f"F.gelu({self.ref(n.input[0])}" + (", approximate='tanh')" if ap == "tanh" else ")"))

    def op_Greater(self, n, a): self.binary(n, "torch.gt({}, {})")
    def op_Less(self, n, a): self.binary(n, "torch.lt({}, {})")
    def op_Equal(self, n, a): self.binary(n, "torch.eq({}, {})")
    def op_GreaterOrEqual(self, n, a): self.binary(n, "torch.ge({}, {})")
    def op_LessOrEqual(self, n, a): self.binary(n, "torch.le({}, {})")
    def op_Not(self, n, a): self.out(n, f"torch.logical_not({self.ref(n.input[0])})")
    def op_And(self, n, a): self.out(n, f"torch.logical_and({self.ref(n.input[0])}, {self.ref(n.input[1])})")

    def op_Where(self, n, a):
        c, x, y = (self.ref(v) for v in n.input)
        self.out(n, f"torch.where({c}, {x}, {y})")

    def op_Cast(self, n, a):
        to = a["to"]
        self.need(to in TORCH_DTYPE, n, "to", to, f"no torch dtype mapped for ONNX element type {to}")
        self.out(n, f"{self.ref(n.input[0])}.to({TORCH_DTYPE[to]})")

    def op_Clip(self, n, a):
        lo = n.input[1] if len(n.input) > 1 and n.input[1] else None
        hi = n.input[2] if len(n.input) > 2 and n.input[2] else None
        args = [self.ref(n.input[0])]
        for v, kw in ((lo, "min"), (hi, "max")):
            if v is not None:
                args.append(f"{kw}={self.ref(v)}")
        self.out(n, f"torch.clamp({', '.join(args)})")

    # -- convolution / pooling
    def _sym_pads(self, n, pads, nd):
        pads = list(pads) if pads is not None else [0] * (2 * nd)
        self.need(len(pads) == 2 * nd, n, "pads", pads, f"expected {2 * nd} values for a {nd}-D op")
        self.need(all(pads[i] == pads[nd + i] for i in range(nd)), n, "pads", pads,
                  "asymmetric pads (begin != end on an axis): torch pads symmetrically; insert an ONNX Pad node or extend the emitter")
        return tuple(pads[:nd])

    def op_Conv(self, n, a):
        r = self.rank(n.input[0])
        self.need(r in (3, 4, 5), n, "input rank", r, "Conv is emitted for 1-D, 2-D and 3-D (input rank 3/4/5) only")
        nd = r - 2
        auto = dec(a.get("auto_pad"), "NOTSET")
        self.need(auto == "NOTSET", n, "auto_pad", auto, "only NOTSET (explicit pads) is emitted; SAME_*/VALID are not")
        pads = self._sym_pads(n, a.get("pads"), nd)
        w = self.ref(n.input[1])
        b = self.ref(n.input[2]) if len(n.input) > 2 and n.input[2] else "None"
        tup = lambda v: tuple(v)
        self.out(n, f"F.conv{nd}d({self.ref(n.input[0])}, {w}, {b}, stride={tup(a.get('strides', [1] * nd))}, "
                    f"padding={pads}, dilation={tup(a.get('dilations', [1] * nd))}, groups={a.get('group', 1)})")

    # ConvTranspose, 1-D/2-D/3-D, any group/dilation/strides, NOTSET / VALID / SAME_* auto_pad, explicit (also asymmetric) pads,
    # output_padding and the output_shape attribute. torch's conv_transpose only crops symmetric padding, so the conv is emitted
    # with padding=0 and the ONNX pads (begin/end per axis) are applied as a static slice of the result.
    def op_ConvTranspose(self, n, a):
        x = n.input[0]
        w = self.ref(n.input[1])
        b = self.ref(n.input[2]) if len(n.input) > 2 and n.input[2] else "None"
        r = self.rank(x)
        self.need(r in (3, 4, 5), n, "input rank", r, "ConvTranspose is emitted for input rank 3/4/5 only")
        nd = r - 2
        ks = list(a.get("kernel_shape") or self.shape[n.input[1]][2:])
        st = list(a.get("strides", [1] * nd))
        dl = list(a.get("dilations", [1] * nd))
        op = list(a.get("output_padding", [0] * nd))
        grp = a.get("group", 1)
        auto = dec(a.get("auto_pad"), "NOTSET")
        self.need(auto in ("NOTSET", "VALID", "SAME_UPPER", "SAME_LOWER"), n, "auto_pad", auto, "unknown auto_pad")
        full = [st[i] * (self.shape[x][2 + i] - 1) + op[i] + (ks[i] - 1) * dl[i] + 1 for i in range(nd)]
        if auto in ("SAME_UPPER", "SAME_LOWER") or "output_shape" in a:
            out_sp = list(a["output_shape"])[-nd:] if "output_shape" in a else [self.shape[x][2 + i] * st[i] for i in range(nd)]
            total = [full[i] - out_sp[i] for i in range(nd)]
            small = [t // 2 for t in total]
            big = [t - s for t, s in zip(total, small)]
            # ONNX spec: SAME_UPPER puts the smaller half at the beginning; SAME_LOWER and output_shape (with
            # auto_pad NOTSET) put the larger half at the beginning. The regression checks compare with ORT.
            pb, pe = (small, big) if auto == "SAME_UPPER" else (big, small)
        elif auto == "VALID":
            pb = pe = [0] * nd
        else:
            pads = a.get("pads", [0] * (2 * nd))
            pb, pe = list(pads[:nd]), list(pads[nd:])
        self.need(all(v >= 0 for v in pb + pe), n, "pads/output_shape", (pb, pe), "negative total padding (output larger than the full transposed convolution)")
        fn = {1: "conv_transpose1d", 2: "conv_transpose2d", 3: "conv_transpose3d"}[nd]
        tup = lambda v: tuple(v) if nd > 1 else v[0]
        expr = (f"F.{fn}({self.ref(x)}, {w}, {b}, stride={tup(st)}, padding={tup([0] * nd)}, "
                f"output_padding={tup(op)}, groups={grp}, dilation={tup(dl)})")
        if any(pb) or any(pe):
            name = self.out(n, expr)
            idx = ", ".join(":" for _ in range(2)) + "".join(
                f", {pb[i] or ''}:{('-%d' % pe[i]) if pe[i] else ''}" for i in range(nd))
            self.lines.append(f"{name} = {name}[{idx}]")
        else:
            self.out(n, expr)

    def op_MaxPool(self, n, a):
        ks = list(a["kernel_shape"])
        nd = len(ks)
        r = self.rank(n.input[0])
        self.need(nd in (1, 2, 3) and r == nd + 2, n, "kernel_shape/input rank", (ks, r), "MaxPool is emitted for 1-D, 2-D, 3-D with an N,C,spatial input")
        auto = dec(a.get("auto_pad"), "NOTSET")
        self.need(auto == "NOTSET", n, "auto_pad", auto, "only NOTSET (explicit pads) is emitted; SAME_*/VALID are not")
        dil = list(a.get("dilations", [1] * nd))
        self.need(all(d == 1 for d in dil), n, "dilations", dil, "dilations other than 1 are not emitted")
        self.need(not (len(n.output) > 1 and n.output[1]), n, "outputs", list(n.output), "the Indices output of MaxPool is not emitted")
        pads = self._sym_pads(n, a.get("pads"), nd)
        self.need(all(p <= k // 2 for p, k in zip(pads, ks)), n, "pads", list(pads), f"torch max_pool requires pad <= kernel_size/2 (kernel {ks})")
        self.out(n, f"F.max_pool{nd}d({self.ref(n.input[0])}, kernel_size={tuple(ks)}, "
                    f"stride={tuple(a.get('strides', [1] * nd))}, padding={pads}, "
                    f"ceil_mode={bool(a.get('ceil_mode', 0))})")

    def op_Gemm(self, n, a):
        self.need(a.get("alpha", 1.0) == 1.0, n, "alpha", a.get("alpha"), "alpha != 1 is not emitted")
        self.need(a.get("beta", 1.0) == 1.0, n, "beta", a.get("beta"), "beta != 1 is not emitted")
        self.need(not a.get("transA", 0), n, "transA", a.get("transA"), "transA=1 is not emitted")
        x = self.ref(n.input[0])
        if n.input[1] in self.consts:
            w = self.consts[n.input[1]]
            # F.linear wants [out, in]; MatMul-style weights are stored [in, out]
            wexpr = self.buffer(n.input[1]) if a.get("transB", 0) else self.buffer(
                n.input[1], np.ascontiguousarray(w.T), ".T", f"transposed copy of initializer {n.input[1]!r} ([in,out] -> [out,in] for F.linear)")
            nout = w.shape[0] if a.get("transB", 0) else w.shape[1]
        else:
            wexpr = self.ref(n.input[1]) if a.get("transB", 0) else f"{self.ref(n.input[1])}.T"
            sh = self.shape.get(n.input[1])
            nout = None if sh is None else (sh[0] if a.get("transB", 0) else sh[1])
        b = "None"
        if len(n.input) > 2 and n.input[2]:
            bs = self.shape.get(n.input[2])
            self.need(bs is not None and len(bs) == 1 and (nout is None or bs[0] == nout), n, "C (bias) shape", bs,
                      f"only a 1-D bias of length N={nout} is emitted (not scalar, [1,N] or [M,N])")
            b = self.tref(n.input[2])
        self.out(n, f"F.linear({x}, {wexpr}, {b})")

    def op_LayerNorm(self, n, a):
        x, g, b = n.input
        c = self.shape[x][-1]
        gb = [self.buffer(v) if v else "None" for v in (g, b)]
        self.out(n, f"F.layer_norm({self.ref(x)}, ({c},), {gb[0]}, {gb[1]}, eps={a['epsilon']!r})")

    # Native ONNX LayerNormalization (opset 17+; the dynamo exporter emits it directly, so fuse_layernorm never sees a decomposition).
    # Emitted as F.layer_norm over the trailing dims axis..rank-1, i.e. the same call the fused LayerNorm path emits. Scale of the normalised
    # shape -> weight; a broadcastable scale/bias of another shape falls back to an un-affine F.layer_norm plus Mul/Add; scale-only (no bias)
    # allowed. Mean/InvStdDev outputs and non-fp32 inputs (stash_type) are rejected loudly instead of silently dropped.
    def op_LayerNormalization(self, n, a):
        x = n.input[0]
        scale = n.input[1]
        bias = n.input[2] if len(n.input) > 2 and n.input[2] else None
        r = self.rank(x)
        axis = a.get("axis", -1) % r
        shp = tuple(self.shape[x][axis:])
        self.need(None not in shp, n, "normalised dims", shp, "LayerNormalization over a dynamic dim")
        self.need(not any(o for o in n.output[1:]), n, "outputs", list(n.output), "LayerNormalization Mean/InvStdDev outputs are not emitted")
        self.need(self.dtype[x] == 1, n, "input dtype", self.dtype[x], "LayerNormalization: only float32 input supported (stash_type semantics not emitted)")
        eps = float(a.get("epsilon", 1e-5))
        xe = self.ref(x)
        sshape = tuple(self.shape[scale])
        if sshape == shp and (bias is None or tuple(self.shape[bias]) == shp):
            w = self.tref(scale)
            b = "None" if bias is None else self.tref(bias)
            self.out(n, f"F.layer_norm({xe}, {shp}, {w}, {b}, eps={eps!r})")
        else:
            name = self.out(n, f"F.layer_norm({xe}, {shp}, None, None, eps={eps!r})")
            self.lines.append(f"{name} = {name} * {self.tref(scale)}")
            if bias is not None:
                self.lines.append(f"{name} = {name} + {self.tref(bias)}")

    # ONNX InstanceNormalization (the lowered GroupNorm(32,256) in Deformable DETR). ONNX: y = (x - mean) / sqrt(var + eps) * scale + B over all
    # spatial dims, biased variance, per (n, c). Emitted as one F.group_norm call with num_groups = C (identical maths, any spatial size;
    # F.instance_norm raises "Expected more than 1 spatial element" for spatial size 1, which ONNX allows: output = B).
    def op_InstanceNormalization(self, n, a):
        x, scale, bias = n.input[0], n.input[1], n.input[2]
        self.need(self.rank(x) is not None and self.rank(x) >= 3, n, "input rank", self.rank(x), "InstanceNormalization expects rank >= 3")
        self.need(self.dtype[x] == 1, n, "input dtype", self.dtype[x], "InstanceNormalization: only float32 supported")
        eps = float(a.get("epsilon", 1e-5))
        self.out(n, f"F.group_norm({self.ref(x)}, {self.shape[x][1]}, {self.tref(scale)}, {self.tref(bias)}, eps={eps!r})")

    # BatchNormalization, inference mode only: y = (x - mean) / sqrt(var + eps) * scale + B with the stored mean/var inputs.
    def op_BatchNormalization(self, n, a):
        self.need(not a.get("training_mode", 0), n, "training_mode", a.get("training_mode"), "training-mode BatchNormalization (batch statistics, running-stat outputs) is not emitted")
        self.need(not any(o for o in n.output[1:]), n, "outputs", list(n.output), "BatchNormalization running_mean/running_var/saved outputs are not emitted")
        x = n.input[0]
        self.need(self.rank(x) is not None and self.rank(x) >= 2, n, "input rank", self.rank(x), "BatchNormalization expects rank >= 2")
        self.need(self.dtype.get(x) in (1, 11), n, "input dtype", self.dtype.get(x), "only float32/float64 BatchNormalization is emitted")
        scale, bias, mean, var = (self.tref(v) for v in n.input[1:5])
        self.out(n, f"F.batch_norm({self.ref(x)}, {mean}, {var}, {scale}, {bias}, training=False, eps={float(a.get('epsilon', 1e-5))!r})")

    # Dropout in inference is the identity (ratio and seed are irrelevant); a mask output or training_mode=1 would need the random mask.
    def op_Dropout(self, n, a):
        self.need(not (len(n.output) > 1 and n.output[1]), n, "outputs", list(n.output), "the Dropout mask output is not emitted")
        if len(n.input) > 2 and n.input[2]:
            tm = self.const(n.input[2])
            self.need(tm is not None and not bool(np.asarray(tm).reshape(-1)[0]), n, "training_mode",
                      None if tm is None else bool(np.asarray(tm).reshape(-1)[0]), "only a constant training_mode=false (inference) is emitted")
        self.names[n.output[0]] = self.ref(n.input[0])

    # Pad: constant (static pads incl. negative = crop), reflect and edge (torch 'replicate'). pads / constant_value / axes must be constant.
    def op_Pad(self, n, a):
        mode = dec(a.get("mode"), "constant")
        self.need(mode in ("constant", "reflect", "edge"), n, "mode", mode, "only constant, reflect and edge are emitted (wrap is not)")
        x = n.input[0]
        r = self.rank(x)
        self.need(r is not None and self.static(x), n, "input shape", self.shape.get(x), "Pad needs a static input shape")
        pads = self.ints(n.input[1]) if len(n.input) > 1 and n.input[1] else None
        self.need(pads is not None, n, "pads", "<not a constant>", "Pad with pads computed at run time is not emitted (fold them to a constant)")
        axes = None
        if len(n.input) > 3 and n.input[3]:
            axes = self.ints(n.input[3])
            self.need(axes is not None, n, "axes", "<not a constant>", "Pad with non-constant axes is not emitted")
            axes = [v % r for v in axes]
        else:
            axes = list(range(r))
        k = len(axes)
        self.need(len(pads) == 2 * k, n, "pads", pads, f"expected {2 * k} values (2 x number of padded axes {k})")
        pb, pe = [0] * r, [0] * r
        for i, ax in enumerate(axes):
            pb[ax], pe[ax] = pads[i], pads[k + i]
        value = 0
        if len(n.input) > 2 and n.input[2]:
            cv = self.const(n.input[2])
            self.need(cv is not None, n, "constant_value", "<not a constant>", "Pad with a run-time constant_value is not emitted")
            value = np.asarray(cv).reshape(-1)[0]
        if not any(pb) and not any(pe):
            self.names[n.output[0]] = self.ref(x)
            return
        lo = min(d for d in range(r) if pb[d] or pe[d])
        shp = self.shape[x]
        if mode == "constant":
            pl = []
            for d in range(r - 1, lo - 1, -1):
                pl += [pb[d], pe[d]]
            vexpr = self.scalar(np.asarray(value)) if self.dtype.get(x) != 9 else repr(bool(value))
            self.out(n, f"F.pad({self.ref(x)}, {tuple(pl)}, mode='constant', value={vexpr})")
            return
        # reflect / edge
        self.need(min(pb + pe) >= 0, n, "pads", pads, f"negative pads are only emitted in constant mode (torch {mode} padding cannot crop)")
        kt = r - lo
        self.need(kt <= 3, n, "pads", pads, f"torch reflect/replicate padding handles at most the last 3 dims; this pads {kt}")
        if mode == "reflect":
            self.need(all(max(pb[d], pe[d]) < shp[d] for d in range(lo, r)), n, "pads", pads,
                      f"reflect padding must be smaller than the padded dim {shp[lo:]} (torch rejects it; ORT behaviour beyond that is not reproduced)")
        tmode = "reflect" if mode == "reflect" else "replicate"
        pl = []
        for d in range(r - 1, lo - 1, -1):
            pl += [pb[d], pe[d]]
        if r in (kt + 1, kt + 2):
            self.out(n, f"F.pad({self.ref(x)}, {tuple(pl)}, mode={tmode!r})")
        else:  # torch wants (batch,) channel, spatial...: view the leading dims as one channel dim
            lead = int(np.prod(shp[:lo])) if lo else 1
            name = ident(n.output[0])
            self.lines.append(f"{name} = F.pad({self.ref(x)}.reshape((1, {lead}) + {tuple(shp[lo:])}), {tuple(pl)}, mode={tmode!r})")
            oshape = tuple(shp[:lo]) + tuple(shp[d] + pb[d] + pe[d] for d in range(lo, r))
            self.lines.append(f"{name} = {name}.reshape({oshape})")
            self.names[n.output[0]] = name

    def op_Transpose(self, n, a):
        if "perm" in a:
            perm = list(a["perm"])
        else:  # ONNX default: reverse the axes
            r = self.rank(n.input[0])
            self.need(r is not None, n, "perm", None, "perm absent and the input rank is unknown")
            perm = list(range(r))[::-1]
        self.out(n, f"{self.ref(n.input[0])}.permute({', '.join(map(str, perm))})")

    def op_Reshape(self, n, a):
        x, s = n.input
        shp = self.ints(s)
        allowzero = a.get("allowzero", 0)
        if allowzero and shp is not None and 0 in shp:
            self.unsup(n, "allowzero", 1, f"allowzero=1 with a literal 0 in the shape {shp}: a 0 then means an empty dim, the emitter's Reshape would copy the input dim or hit an empty tensor; not emitted")
        if allowzero and shp is not None:
            self.allowzero_harmless += 1  # allowzero=1 but no 0 in the shape: identical to allowzero=0
        if self.static(n.output[0]):
            self.out(n, f"{self.ref(x)}.reshape({tuple(self.shape[n.output[0]])})")
        elif shp is not None:
            if 0 in shp:
                self.out(n, f"onnx_ops.onnx_reshape({self.ref(x)}, {shp})")
            else:
                self.out(n, f"{self.ref(x)}.reshape({tuple(shp)})")
        else:
            self.out(n, f"onnx_ops.onnx_reshape({self.ref(x)}, {self.ref(s)}, allowzero={bool(allowzero)})")

    def op_Flatten(self, n, a):
        x = n.input[0]
        if self.static(n.output[0]):
            self.out(n, f"{self.ref(x)}.reshape({tuple(self.shape[n.output[0]])})")
        else:
            ax = a.get("axis", 1) % self.rank(x)  # ONNX Flatten is always 2-D
            expr = f"{self.ref(x)}.reshape(1, -1)" if ax == 0 else f"{self.ref(x)}.flatten(0, {ax - 1}).flatten(1)"
            self.out(n, expr)

    def _axes(self, n, a):
        if "axes" in a:
            return list(a["axes"])
        return self.ints(n.input[1]) if len(n.input) > 1 and n.input[1] else None

    def op_Unsqueeze(self, n, a):
        axes = self._axes(n, a)
        self.need(axes is not None, n, "axes", None, "Unsqueeze axes must be a constant")
        r = self.rank(n.input[0]) + len(axes)
        expr = self.ref(n.input[0])
        for ax in sorted(x % r for x in axes):
            expr = f"{expr}.unsqueeze({ax})"
        self.out(n, expr)

    def op_Squeeze(self, n, a):
        axes = self._axes(n, a)
        r = self.rank(n.input[0])
        expr = self.ref(n.input[0])
        if axes is None:
            expr = f"{expr}.squeeze()"
        else:
            for ax in sorted((x % r for x in axes), reverse=True):
                expr = f"{expr}.squeeze({ax})"
        self.out(n, expr)

    def op_Slice(self, n, a):
        x = n.input[0]
        starts, ends = self.ints(n.input[1]), self.ints(n.input[2])
        r = self.rank(x)
        self.need(starts is not None and ends is not None, n, "starts/ends", "<not constants>", "dynamic Slice is not emitted")
        axes = self.ints(n.input[3]) if len(n.input) > 3 and n.input[3] else list(range(len(starts)))
        steps = self.ints(n.input[4]) if len(n.input) > 4 and n.input[4] else [1] * len(starts)
        self.need(axes is not None and steps is not None, n, "axes/steps", "<not constants>", "dynamic Slice is not emitted")
        idx = [":"] * r
        big = 2 ** 62
        for s, e, ax, st in zip(starts, ends, axes, steps):
            self.need(st > 0, n, "steps", st, "negative Slice step is not emitted")
            s = "" if s == 0 else str(max(s, -big))
            e = "" if e >= big else str(e)
            idx[ax % r] = f"{s}:{e}" + ("" if st == 1 else f":{st}")
        while idx and idx[-1] == ":":
            idx.pop()
        self.out(n, f"{self.ref(x)}[{', '.join(idx) if idx else ':'}]")

    def op_Gather(self, n, a):
        x, i = n.input
        ax = a.get("axis", 0) % self.rank(x)
        c = self.const(i)
        if c is not None and c.ndim == 0:
            self.out(n, f"{self.ref(x)}.select({ax}, {int(c)})")
            return
        if c is not None:
            idx = self.buffer(i, np.where(c < 0, c + self.shape[x][ax], c).astype(np.int64), ".idx",
                              f"initializer {i!r} with negative indices wrapped (int64)")
        else:
            idx = self.ref(i)
        flat = f"torch.index_select({self.ref(x)}, {ax}, {idx}.reshape(-1))"
        if self.rank(i) == 1:
            self.out(n, flat)
        elif self.static(n.output[0]):
            self.out(n, f"{flat}.reshape({tuple(self.shape[n.output[0]])})")
        else:  # scalar or n-d dynamic index
            xs = f"{self.ref(x)}.shape"
            self.out(n, f"{flat}.reshape({xs}[:{ax}] + {idx}.shape + {xs}[{ax + 1}:])")

    def op_Concat(self, n, a):
        xs = ", ".join(self.buffer(v) if v in self.consts else self.ref(v) for v in n.input)
        if all(self.static(v) for v in n.input):
            self.out(n, f"torch.cat([{xs}], dim={a['axis']})")
        else:
            self.out(n, f"onnx_ops.cat_skip_empty([{xs}], dim={a['axis']})")

    def op_Split(self, n, a):
        sizes = list(a["split"]) if "split" in a else (self.ints(n.input[1]) if len(n.input) > 1 and n.input[1] else None)
        has_split_input = len(n.input) > 1 and bool(n.input[1])
        self.need(sizes is not None or not has_split_input, n, "split", "<not a constant>", "Split sizes computed at run time are not emitted")
        x = self.ref(n.input[0])
        ax = a.get("axis", 0)
        if len(n.output) == 1:
            self.names[n.output[0]] = x
            return
        if sizes is None:
            dim = self.shape[n.input[0]][ax]
            num = a.get("num_outputs", len(n.output))
            self.need(num == len(n.output), n, "num_outputs", num, f"num_outputs differs from the {len(n.output)} outputs")
            # ONNX (opset 18): chunk = ceil(dim / num_outputs); the last chunk is the smaller remainder (7 into 2 is [4, 3])
            chunk = -(-dim // num)
            sizes = [chunk] * (num - 1) + [dim - chunk * (num - 1)]
            self.need(sizes[-1] >= 0, n, "num_outputs", num, f"cannot split dim {dim} into {num} chunks of ceil(dim/num_outputs)={chunk}")
        names = [ident(o) for o in n.output]
        self.lines.append(f"{', '.join(names)} = torch.split({x}, {sizes}, dim={ax})")
        for o, nm in zip(n.output, names):
            self.names[o] = nm

    def _reduce(self, n, a, fn):
        axes = self._axes(n, a)
        if axes is not None and len(axes) == 0:
            axes = None
        if a.get("noop_with_empty_axes", 0) and axes is None:
            self.unsup(n, "noop_with_empty_axes", 1, "noop_with_empty_axes=1 with empty/absent axes means identity in the spec; onnxruntime rejects it, so it is not emitted")
        kd = bool(a.get("keepdims", 1))
        x = self.ref(n.input[0])
        if axes is None:
            expr = f"{x}.{fn}()"
            if kd:
                expr = f"{expr}.reshape({tuple([1] * self.rank(n.input[0]))})"
        else:
            expr = f"{x}.{fn}(dim={tuple(axes)}, keepdim={kd})"
        self.out(n, expr)

    def op_ReduceMean(self, n, a): self._reduce(n, a, "mean")
    def op_ReduceSum(self, n, a): self._reduce(n, a, "sum")
    def op_ReduceMax(self, n, a): self._reduce(n, a, "amax")
    def op_ReduceMin(self, n, a): self._reduce(n, a, "amin")

    def op_ArgMin(self, n, a):
        self.need(not a.get("select_last_index", 0), n, "select_last_index", a.get("select_last_index"), "select_last_index=1 is not emitted")
        self.out(n, f"torch.argmin({self.ref(n.input[0])}, dim={a.get('axis', 0)}, keepdim={bool(a.get('keepdims', 1))})")

    # TopK via a STABLE sort: ONNX returns equal values in index order (lower index first) for largest and smallest, which
    # torch.topk does not guarantee. k must be constant. sorted=0 (order unspecified) is emitted as sorted.
    def op_TopK(self, n, a):
        k = self.ints(n.input[1])
        self.need(k is not None and len(k) == 1, n, "K", "<not a constant>", "TopK with a run-time K is not emitted")
        ax = a.get("axis", -1)
        largest = bool(a.get("largest", 1))
        self.need(a.get("sorted", 1) == 1, n, "sorted", a.get("sorted"), "sorted=0 leaves the output order unspecified and onnxruntime's unsorted order differs from a sorted result; only sorted=1 is emitted")
        sv, si = ident(n.output[0] + "_sorted"), ident(n.output[0] + "_sorted_idx")
        self.lines.append(f"{sv}, {si} = torch.sort({self.ref(n.input[0])}, dim={ax}, descending={largest}, stable=True)")
        self.out(n, f"{sv}.narrow({ax}, 0, {k[0]})")
        if len(n.output) > 1 and n.output[1]:
            self.out(n, f"{si}.narrow({ax}, 0, {k[0]})", 1)

    def op_Tile(self, n, a):
        reps = self.ints(n.input[1])
        self.need(reps is not None, n, "repeats", "<not a constant>", "Tile repeats must be constant")
        self.out(n, f"{self.ref(n.input[0])}.repeat({tuple(reps)})")

    def op_Expand(self, n, a):
        x = self.ref(n.input[0])
        if self.static(n.output[0]):
            self.out(n, f"{x}.expand({tuple(self.shape[n.output[0]])})")
        else:
            shp = self.ints(n.input[1])
            shp = repr(tuple(shp)) if shp is not None else f"tuple({self.ref(n.input[1])}.tolist())"
            self.out(n, f"{x}.expand(torch.broadcast_shapes({x}.shape, {shp}))")

    def op_Shape(self, n, a):
        x = n.input[0]
        start, end = a.get("start", 0), a.get("end")
        sl = "" if (start == 0 and end is None) else f"[{start}:{'' if end is None else end}]"
        if self.static(x):
            self.out(n, f"torch.tensor({self.shape[x]}{sl}, dtype=torch.int64)")
        else:
            self.out(n, f"torch.tensor(list({self.ref(x)}.shape){sl}, dtype=torch.int64)")

    def op_ConstantOfShape(self, n, a):
        val = numpy_helper.to_array(a["value"]) if "value" in a else np.zeros(1, np.float32)
        dt = TORCH_DTYPE[onnx.helper.np_dtype_to_tensor_dtype(val.dtype)]
        shp = self.ints(n.input[0])
        shp = repr(tuple(shp)) if shp is not None else f"tuple({self.ref(n.input[0])}.tolist())"
        self.out(n, f"torch.full({shp}, {self.scalar(val)}, dtype={dt})")

    def op_Range(self, n, a):
        args = []
        for v in n.input:
            c = self.const(v)
            args.append(self.scalar(c) if c is not None else f"{self.ref(v)}.item()")
        self.out(n, f"torch.arange({', '.join(args)}, dtype={TORCH_DTYPE[self.dtype[n.output[0]]]})")

    def op_NonZero(self, n, a): self.out(n, f"onnx_ops.nonzero({self.ref(n.input[0])})")

    def op_GatherND(self, n, a):
        self.need(not a.get("batch_dims", 0), n, "batch_dims", a.get("batch_dims"), "batch_dims != 0 is not emitted")
        self.out(n, f"onnx_ops.gather_nd({self.ref(n.input[0])}, {self.ref(n.input[1])})")

    def op_ScatterND(self, n, a):
        data, idx, upd = n.input
        c = self.const(idx)
        if c is None or not self.static(data):
            self.out(n, f"onnx_ops.scatter_nd({self.ref(data)}, {self.ref(idx)}, {self.ref(upd)})")
            return
        shp = self.shape[data]
        k = c.shape[-1]
        ranges = []
        for j in range(k):
            vals = np.unique(c[..., j] % shp[j])
            if not (vals == np.arange(vals[0], vals[0] + len(vals))).all():
                ranges = None
                break
            ranges.append((int(vals[0]), int(vals[0]) + len(vals)))
        if ranges is not None:
            grid = np.stack(np.meshgrid(*[np.arange(s, e) for s, e in ranges], indexing="ij"), -1)
            if grid.size != (c % np.array(shp[:k])).size or not (grid.reshape(c.shape) == c % np.array(shp[:k])).all():
                ranges = None
        if ranges is None:
            self.out(n, f"onnx_ops.scatter_nd({self.ref(data)}, {self.buffer(idx)}, {self.ref(upd)})")
            return
        box = [e - s for s, e in ranges] + shp[k:]
        partial = [j for j, (s, e) in enumerate(ranges) if (s, e) != (0, shp[j])]
        u = f"{self.ref(upd)}.reshape({tuple(box)})"
        d = self.ref(data)
        if not partial:
            self.out(n, u)
        elif len(partial) == 1:
            # write the updated slab back with a concat instead of an in-place copy
            j = partial[0]
            s, e = ranges[j]
            pre = ":, " * j
            parts = ([f"{d}[{pre}:{s}]"] if s > 0 else []) + [u] + ([f"{d}[{pre}{e}:]"] if e < shp[j] else [])
            self.out(n, f"torch.cat([{', '.join(parts)}], dim={j})")
        else:
            sl = ", ".join(f"{s}:{e}" for s, e in ranges)
            name = ident(n.output[0])
            self.lines.append(f"{name} = {d}.clone()")
            self.lines.append(f"{name}[{sl}] = {u}")
            self.names[n.output[0]] = name

    def op_GridSample(self, n, a):
        mode = dec(a.get("mode"), "bilinear")
        pad = dec(a.get("padding_mode"), "zeros")
        self.need(mode in ("bilinear", "linear"), n, "mode", mode, "only bilinear (+ zeros padding) is emitted")
        self.need(pad == "zeros", n, "padding_mode", pad, "only zeros padding (+ bilinear) is emitted")
        self.out(n, f"onnx_ops.grid_sample({self.ref(n.input[0])}, {self.ref(n.input[1])}, "
                    f"align_corners={bool(a.get('align_corners', 0))})")

    # Resize: mode=nearest (resize_nearest_index + index_select / F.interpolate) and mode=linear (onnx_ops.resize_linear: separable
    # per-axis linear interpolation with float32 index maths in onnxruntime's operation order). cubic, antialias=1, roi, exclude_outside,
    # tf_crop_and_resize, keep_aspect_ratio_policy != stretch and Resize `axes` are rejected.
    @staticmethod
    def resize_nearest_index(n_in, n_out, scale, coord, near):
        """Source index per output position, ONNX Resize-18 semantics in float32 (as ORT computes them)."""
        x = np.arange(n_out, dtype=np.float32)
        scale = np.float32(scale)
        if coord == "asymmetric":
            o = x / scale
        elif coord == "half_pixel":
            o = (x + np.float32(0.5)) / scale - np.float32(0.5)
        elif coord == "pytorch_half_pixel":
            o = (x + np.float32(0.5)) / scale - np.float32(0.5) if n_out > 1 else np.zeros_like(x)
        elif coord == "align_corners":
            o = x * np.float32(n_in - 1) / np.float32(n_out - 1) if n_out > 1 else np.zeros_like(x)
        else:
            raise ValueError(f"coordinate_transformation_mode={coord}")
        fl = np.floor(o)
        if near == "floor":
            idx = fl
        elif near == "ceil":
            idx = np.ceil(o)
        elif near == "round_prefer_floor":
            idx = np.where(o - fl > 0.5, fl + 1, fl)
        elif near == "round_prefer_ceil":
            idx = np.where(o - fl >= 0.5, fl + 1, fl)
        else:
            raise ValueError(f"nearest_mode={near}")
        return np.clip(idx, 0, n_in - 1).astype(np.int64)

    def op_Resize(self, n, a):
        mode = dec(a.get("mode"), "nearest")
        coord = dec(a.get("coordinate_transformation_mode"), "half_pixel")
        near = dec(a.get("nearest_mode"), "round_prefer_floor")
        self.need(mode in ("nearest", "linear"), n, "mode", mode, "only nearest and linear are emitted (cubic is not)")
        self.need(not (len(n.input) > 1 and n.input[1]), n, "roi", n.input[1] if len(n.input) > 1 else None, "Resize with a roi input is not emitted")
        self.need(dec(a.get("keep_aspect_ratio_policy"), "stretch") == "stretch", n, "keep_aspect_ratio_policy", dec(a.get("keep_aspect_ratio_policy")), "only stretch is emitted")
        self.need(not a.get("antialias", 0), n, "antialias", a.get("antialias"), "antialias=1 is not emitted")
        self.need("axes" not in a, n, "axes", list(a.get("axes", [])), "the Resize `axes` attribute (opset 18) is not emitted")
        x = n.input[0]
        ishape, oshape = self.shape[x], self.shape[n.output[0]]
        self.need(self.static(x) and self.static(n.output[0]), n, "shapes", (ishape, oshape), "dynamic Resize shapes")
        scales = self.const(n.input[2]) if len(n.input) > 2 and n.input[2] else None
        if scales is not None:
            scales = np.asarray(scales, np.float32).reshape(-1)
        else:
            self.need(len(n.input) > 3 and n.input[3] and self.const(n.input[3]) is not None, n, "scales/sizes", "<not constants>", "dynamic Resize sizes/scales")
        if mode == "linear":
            self.need(coord in ("half_pixel", "pytorch_half_pixel", "align_corners", "asymmetric"), n, "coordinate_transformation_mode", coord,
                      f"linear Resize with coordinate mode {coord} is not emitted")
            self.need(not a.get("exclude_outside", 0), n, "exclude_outside", a.get("exclude_outside"), "exclude_outside=1 is not emitted")
            axes, outs, scs = [], [], []
            for ax, (i, o) in enumerate(zip(ishape, oshape)):
                sc = scales[ax] if scales is not None else np.float32(o) / np.float32(i)
                if i == o and sc == 1:
                    continue
                axes.append(ax); outs.append(int(o)); scs.append(float(np.float32(sc)))
            if not axes:
                self.names[n.output[0]] = self.ref(x)
                return
            self.out(n, f"onnx_ops.resize_linear({self.ref(x)}, axes={tuple(axes)}, out_sizes={tuple(outs)}, "
                        f"scales={tuple(scs)}, coord={coord!r})")
            return
        self.need(coord in ("asymmetric", "half_pixel", "pytorch_half_pixel", "align_corners"), n, "coordinate_transformation_mode", coord,
                  f"nearest Resize with coordinate mode {coord} is not emitted")
        self.need(near in ("floor", "ceil", "round_prefer_floor", "round_prefer_ceil"), n, "nearest_mode", near, "unknown nearest_mode")
        idxs = {}
        for ax, (i, o) in enumerate(zip(ishape, oshape)):
            sc = scales[ax] if scales is not None else np.float32(o) / np.float32(i)
            if i == o and sc == 1:
                continue
            idxs[ax] = self.resize_nearest_index(i, o, sc, coord, near)
        if not idxs:
            self.names[n.output[0]] = self.ref(x)
            return
        # integer-factor upsampling of H, W of a 4-D tensor (what an exported nn.Upsample gives): F.interpolate
        if len(ishape) == 4 and set(idxs) <= {2, 3} and all(
                ishape[ax] > 0 and oshape[ax] % ishape[ax] == 0 and
                (idxs[ax] == np.arange(oshape[ax]) // (oshape[ax] // ishape[ax])).all() for ax in idxs):
            f = tuple(float(oshape[ax] // ishape[ax]) if ax in idxs else 1.0 for ax in (2, 3))
            self.out(n, f"F.interpolate({self.ref(x)}, scale_factor={f}, mode='nearest')")
            return
        expr = self.ref(x)
        for ax, idx in sorted(idxs.items()):
            b = self.buffer(n.output[0], idx, f".idx{ax}", f"Resize {n.name!r} source-index table for axis {ax} (int64)")
            expr = f"torch.index_select({expr}, {ax}, {b})"
        self.out(n, expr)


# ---------------------------------------------------------------- departures

# "Anonymous" generated name = carries no information about the model structure and cannot be looked up in the delivered ONNX:
#   _v_N / v_N   onnxsim/exporter anonymous value (also this converter's prefix for names starting with a digit)
#   val_N        dynamo-exporter anonymous constant (also val_N_T, the transposed Gemm weight this converter makes)
#   getitem(_N)  dynamo-exporter Slice/Squeeze/Gather output
#   c_N          this converter's prefix for buffers whose ONNX name starts with a digit
#   N            a bare number
# optionally followed by the converter's own suffixes _T and a de-duplication _N.
ANON = re.compile(r"^(_+v_?\d+|v_\d+|val_\d+|getitem(_\d+)?|c_\d+|\d+)(_T)?(_\d+)?$")
# informational, NOT counted as anonymous: exporter-generic names such as add_12, layer_norm_3, matmul_7 (op name + counter).
GENERIC = re.compile(r"^[A-Za-z][A-Za-z_]*_\d+$")
LIST_MAX = 60


def graph_stats(model):
    g = model.graph
    inits = {i.name for i in g.initializer}
    cnodes = {n.output[0] for n in g.node if n.op_type == "Constant"}
    hist = {}
    for n in g.node:
        hist[n.op_type] = hist.get(n.op_type, 0) + 1
    outs = {o for n in g.node for o in n.output if o}
    return dict(nodes=len(g.node), hist=hist, inits=inits, consts=inits | cnodes, node_outputs=outs)


def _names(lst):
    lst = list(lst)
    return ", ".join(lst[:LIST_MAX]) + (f", ... (+{len(lst) - LIST_MAX} more)" if len(lst) > LIST_MAX else "")


def classify_weights(em, orig_inits):
    """-> (verbatim keys, {key: why} for weights.pt keys that are not a delivered initializer byte for byte)."""
    verbatim, derived = [], {}
    for attr, (key, arr, k) in em.buffers.items():
        if attr in em.derived:
            derived[key] = em.derived[attr]
        elif key in orig_inits and orig_inits[key].shape == arr.shape and orig_inits[key].dtype == arr.dtype \
                and orig_inits[key].tobytes() == np.ascontiguousarray(arr).tobytes():
            verbatim.append(key)
        else:
            derived[key] = ("constant produced by onnxsim constant folding (or a Constant node / rewrite): its name is not an initializer "
                            "of the delivered ONNX, or its value differs")
    return verbatim, derived


def departures_summary(rel, optimize, fold, before, after, em, orig_inits, ln_fused, notes):
    out = [f"DEPARTURES {rel}",
           f"  flags: onnxsim graph rewrites (optimizer) {'ON (--optimize)' if optimize else 'OFF (default)'}; constant folding {'ON' if fold else 'OFF (--no-fold)'}; shape inference ON",
           "  simplify calls: " + ", ".join(f"{st}(perform_optimization={po}, constant_folding={cf})" for st, po, cf in SIMPLIFY_LOG)]
    for nt in notes:
        out.append("  " + nt)
    out.append(f"  nodes: original {before['nodes']} -> simplified graph handed to the emitter {after['nodes']} (delta {after['nodes'] - before['nodes']:+d}); "
               f"emitted forward() lines: {len(em.lines)}")
    if ln_fused:
        out.append(f"  decomposed LayerNorm patterns fused into one node (fuse_layernorm): {ln_fused}")
    ops = sorted(set(before["hist"]) | set(after["hist"]))
    out.append("  op-type histogram original -> simplified (changed types marked *):")
    out.append("    " + ", ".join(f"{o} {before['hist'].get(o, 0)}->{after['hist'].get(o, 0)}{'*' if before['hist'].get(o, 0) != after['hist'].get(o, 0) else ''}" for o in ops))
    bc, ac = before["consts"], after["consts"]
    new = sorted(ac - bc)
    folded = [c for c in new if c in before["node_outputs"]]   # new constant carrying the name of a former node output: that node was evaluated
    fresh = [c for c in new if c not in before["node_outputs"]]  # new constant with a name that never existed: created by a rewrite/fusion/fold
    out.append(f"  constants (initializers + Constant nodes): original {len(bc)} -> simplified {len(ac)}; new {len(new)} = {len(folded)} folded results "
               f"keeping the name of the node output they replace + {len(fresh)} constants with fresh names")
    if new:
        out.append("    new: " + _names(new))
    gone = sorted(before["inits"] - ac)
    out.append(f"  ONNX initializers no longer present under their name: {len(gone)} of {len(before['inits'])}")
    if gone:
        out.append("    " + _names(gone))
    keep = sorted(before["node_outputs"] & after["node_outputs"])
    out.append(f"  original node outputs still produced by a node under the same name: {len(keep)} of {len(before['node_outputs'])} "
               f"(rest were fused, folded to constants, renamed or are not live)")
    names = [x.strip() for l in em.lines for x in l.split(" = ", 1)[0].split(",")]  # lhs, incl. tuple unpacking
    variables = sorted(set(v for v in names if v.isidentifier()))
    bufs = list(em.buffers)
    van = [v for v in variables if ANON.match(v)]
    ban = [b for b in bufs if ANON.match(b)]
    out.append(f"  generated names: forward variables {len(variables)} (anonymous {len(van)}, exporter-generic op_N {sum(bool(GENERIC.match(v)) and not ANON.match(v) for v in variables)}); "
               f"buffers {len(bufs)} (anonymous {len(ban)}, exporter-generic {sum(bool(GENERIC.match(b)) and not ANON.match(b) for b in bufs)})")
    out.append("  anonymous = regex " + ANON.pattern + "  (_v_N, v_N, val_N, getitem_N, c_N, bare numbers; optional _T and _N suffixes)")
    verbatim, derived = classify_weights(em, orig_inits)
    out.append(f"  weights.pt: {len(em.buffers)} tensors; {len(verbatim)} keys are delivered ONNX initializers, byte for byte; {len(derived)} are derived or folded:")
    for k, why in list(derived.items())[:LIST_MAX]:
        out.append(f"    {k}: {why}")
    if len(derived) > LIST_MAX:
        out.append(f"    ... (+{len(derived) - LIST_MAX} more)")
    if em.allowzero_harmless:
        out.append(f"  Reshape: {em.allowzero_harmless} node(s) have allowzero=1 but no 0 in the shape: identical to allowzero=0, harmless")
    return "\n".join(out), derived


# ---------------------------------------------------------------- output

TEMPLATE = '''"""Plain-PyTorch version of {rel}.

Generated by onnx_to_torch.py from the ONNX graph (onnxsim: shape inference, constant folding {fold}, graph rewrites {opt}). Uses only
torch and onnx_ops.py. Weights: {weights} (state_dict). Its keys are the original ONNX initializer names, EXCEPT the
{nder} derived or folded tensors listed in DERIVED_WEIGHTS below (transposed Gemm weights, normalised index tables, constants produced by
onnxsim folding); {nverb} keys are delivered initializers byte for byte. Linear weights are stored [out, in].
departures.txt next to this file lists every difference from the delivered graph.

Inputs : {inputs}
Outputs: {outputs}
"""
import torch
import torch.nn.functional as F
from torch import nn

import onnx_ops

# attribute name -> weights.pt key (= original ONNX initializer name unless listed in DERIVED_WEIGHTS)
WEIGHT_NAMES = {names}

# weights.pt keys that are NOT a delivered ONNX initializer: key -> what they are
DERIVED_WEIGHTS = {derived}


class Model(nn.Module):
    INPUTS = {input_list}
    OUTPUTS = {output_list}

    def __init__(self):
        super().__init__()
{buffers}

    def state_dict_onnx_names(self):
        return {{WEIGHT_NAMES[k]: v for k, v in self.state_dict().items()}}

    def load_onnx_state_dict(self, sd):
        inv = {{v: k for k, v in WEIGHT_NAMES.items()}}
        self.load_state_dict({{inv[k]: v for k, v in sd.items()}})

    def forward(self, {args}):
{body}
        return {ret}
'''


def load_rewrites(paths):
    import importlib.util
    fns = []
    for p in paths:
        spec = importlib.util.spec_from_file_location(os.path.splitext(os.path.basename(p))[0], p)
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        fns.append(mod.rewrite)
    return fns


def load_prepared(onnx_path, rewrites=(), optimize=False, fold=True, strict=True):
    """Load + prepare (+ rewrites + dead-node removal). Shared by generation and --scan, so both see the same graph."""
    del SIMPLIFY_LOG[:]
    del NOTES[:]
    orig = onnx.load(onnx_path)
    orig_inits = {i.name: numpy_helper.to_array(i) for i in orig.graph.initializer}
    before = graph_stats(orig)
    domains = custom_domains(orig)
    model = prepare(orig, optimize, fold, strict)
    for rewrite in rewrites:
        if rewrite(model):
            model, ok = run_simplify(model, "refold", False, fold)  # refold, static shapes (never optimised; folding follows --no-fold)
            assert ok
    remove_dead_nodes(model.graph)
    return model, before, orig_inits, domains


def generate(onnx_path, py_path, weights_path, rel, rewrites=(), optimize=False, fold=True, departures_path=None):
    import torch
    model, before, orig_inits, _ = load_prepared(onnx_path, rewrites, optimize, fold)
    after = graph_stats(model)
    em = Emitter(model)
    g = model.graph
    inputs = [i.name for i in g.input if i.name not in em.consts]
    for i in inputs:
        em.names[i] = ident(i)
    em.emit()
    if em.errors:
        raise ConversionError(em.gap_report(rel, optimize))
    outs = [em.ref(o.name) for o in g.output]
    sig = lambda v: f"{v.name}{em.shape.get(v.name)} {TORCH_DTYPE.get(em.dtype.get(v.name), '?').replace('torch.', '')}"
    buf_lines = [f"        self.register_buffer({attr!r}, torch.empty({tuple(arr.shape)}, dtype={TORCH_DTYPE[onnx.helper.np_dtype_to_tensor_dtype(arr.dtype)]}))"
                 for attr, (_, arr, _) in em.buffers.items()]
    em.departures, derived = departures_summary(rel, optimize, fold, before, after, em, orig_inits, em.ln_fused, list(NOTES))
    src = TEMPLATE.format(
        rel=rel, weights=os.path.basename(weights_path),
        fold="on" if fold else "OFF", opt="ON" if optimize else "OFF",
        nder=len(derived), nverb=len(em.buffers) - len(derived),
        inputs=", ".join(sig(v) for v in g.input if v.name not in em.consts),
        outputs=", ".join(sig(v) for v in g.output),
        names="{\n" + "".join(f"    {k!r}: {v[0]!r},\n" for k, v in em.buffers.items()) + "}",
        derived="{\n" + "".join(f"    {k!r}: {w!r},\n" for k, w in derived.items()) + "}",
        input_list=inputs, output_list=[o.name for o in g.output],
        buffers="\n".join(buf_lines) or "        pass",
        args=", ".join(ident(i) for i in inputs),
        body="\n".join("        " + l for l in em.lines),
        ret="(" + ", ".join(outs) + ("," if len(outs) == 1 else "") + ")",
    )
    os.makedirs(os.path.dirname(py_path) or ".", exist_ok=True)
    with open(py_path, "w") as f:
        f.write(src)
    torch.save({onnx_name: torch.from_numpy(np.array(arr, copy=True)) for _, (onnx_name, arr, _) in em.buffers.items()},
               weights_path)
    if departures_path:
        with open(departures_path, "a") as f:
            f.write(em.departures + "\n\n")
    return em, len(g.node)


def scan(onnx_path, rel, rewrites=(), optimize=False, fold=True):
    """No generation. -> (report text, number of nodes with a gap)."""
    try:
        model, before, _, domains = load_prepared(onnx_path, rewrites, optimize, fold, strict=False)
        prep_note = ""
    except Exception as e:  # noqa: BLE001  scan what we can: the unsimplified graph
        model = onnx.load(onnx_path)
        domains = custom_domains(model)
        prep_note = f"  WARNING: preparing the graph (onnxsim) failed ({type(e).__name__}: {str(e)[:140]}); scanning the UNSIMPLIFIED graph, shapes may be missing\n"
        remove_dead_nodes(model.graph)
    em = Emitter(model)
    for i in model.graph.input:
        if i.name not in em.consts:
            em.names[i.name] = ident(i.name)
    em.emit()
    hist = {}
    for n in model.graph.node:
        hist[n.op_type] = hist.get(n.op_type, 0) + 1
    ops = ", ".join(f"{k} x{v}" for k, v in sorted(hist.items()))
    lines = [f"SCAN {rel}: {len(model.graph.node)} live nodes after preparation "
             f"(optimizer {'ON' if optimize else 'OFF'}, constant folding {'ON' if fold else 'OFF'})",
             prep_note.rstrip("\n") if prep_note else "",
             f"  op histogram: {ops}",
             "  custom domains: " + (", ".join(f"{d}:{t}" for d, t in domains) if domains else "none")]
    lines += ["  " + nt for nt in NOTES]
    lines.append(em.gap_report(rel, optimize))
    if domains:
        lines.append(f"  GAP: custom-domain ops {[t for _, t in domains]} (only com.microsoft GridSample is remapped): map to a standard op in prepare() or write a helper + emitter")
    nbad = max(len(em.errors), len(domains))
    return "\n".join(l for l in lines if l != ""), nbad


def py_name(rel):
    """model_splitted/0.onnx -> model_splitted/block_00.py (importable names)."""
    d, b = os.path.split(rel[:-5])
    if b.isdigit():
        b = f"block_{int(b):02d}"
    b = b.replace(".", "_")
    return os.path.join(d, b)


def main():
    args = sys.argv[1:]
    if not args or args[0] in ("-h", "--help"):
        print(__doc__)
        return 2
    rewrite_paths, rest = [], []
    optimize, fold, do_scan = False, True, False
    it = iter(args)
    for a in it:
        if a == "--rewrite":
            rewrite_paths.append(next(it))
        elif a == "--optimize":
            optimize = True
        elif a == "--no-fold":
            fold = False
        elif a == "--scan":
            do_scan = True
        elif a == "--no-optimize":
            print("note: --no-optimize is now the default (rewrites OFF); use --optimize for the old behaviour")
        elif a.startswith("--"):
            print(f"unknown flag {a}\n")
            print(__doc__)
            return 2
        else:
            rest.append(a)
    rewrites = load_rewrites(rewrite_paths)
    flags = (f"FLAGS: onnxsim graph rewrites (optimizer) {'ON' if optimize else 'OFF'}, constant folding {'ON' if fold else 'OFF'}, "
             f"shape inference ON, rewrites files: {len(rewrite_paths)}")
    if do_scan:
        src, *only = rest
        dst = None
    else:
        src, dst, *only = rest
    files = only or sorted(os.path.relpath(os.path.join(dp, f), src)
                           for dp, _, fs in os.walk(src) for f in fs if f.endswith(".onnx"))
    print(flags, flush=True)
    failed = 0
    if dst and files:
        os.makedirs(dst, exist_ok=True)
        open(os.path.join(dst, "departures.txt"), "w").write(flags + "\n\n")
    for rel in files:
        if do_scan:
            try:
                text, nbad = scan(os.path.join(src, rel), rel, rewrites, optimize, fold)
                print(text, flush=True)
                failed += bool(nbad)
            except Exception as e:  # noqa: BLE001
                import traceback
                print(f"SCAN FAIL {rel}: {type(e).__name__}: {e}", flush=True)
                traceback.print_exc(limit=4)
                failed += 1
            continue
        base = os.path.join(dst, py_name(rel))
        try:
            em, n = generate(os.path.join(src, rel), base + ".py", base + ".weights.pt", rel, rewrites, optimize, fold,
                             os.path.join(dst, "departures.txt"))
            print(f"GEN {rel} -> {py_name(rel)}.py  lines={len(em.lines)} buffers={len(em.buffers)} "
                  f"layernorm_fused={em.ln_fused} ops={sorted(em.used)}", flush=True)
            print(em.departures, flush=True)
        except ConversionError as e:
            print(f"FAIL {rel}: ConversionError\n{e}", flush=True)
            failed += 1
        except Exception as e:  # noqa: BLE001
            import traceback
            print(f"FAIL {rel}: {type(e).__name__}: {e}", flush=True)
            traceback.print_exc(limit=4)
            failed += 1
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
