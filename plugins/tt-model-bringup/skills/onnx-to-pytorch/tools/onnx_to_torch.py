"""Generate plain-PyTorch source code from a (simplified) ONNX graph.

usage: onnx_to_torch.py [--rewrite REWRITE.py ...] SRC_ROOT DST_ROOT [relpath ...]

--rewrite loads a model-specific graph rewrite (a module defining `rewrite(model) -> int`) and applies it
after `prepare`; repeatable, applied in order. No rewrite is applied by default, so data-dependent ops
(NonZero, GatherND, ...) stay dynamic unless a rewrite replaces them. See examples/.

For each SRC_ROOT/<rel>.onnx writes DST_ROOT/<rel>.py (an nn.Module whose
forward is one torch call per ONNX node) and DST_ROOT/<rel>.weights.pt (a
state_dict keyed by the original ONNX initializer names). The generated code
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

TORCH_DTYPE = {1: "torch.float32", 6: "torch.int32", 7: "torch.int64", 9: "torch.bool",
               10: "torch.float16", 11: "torch.float64"}
INT_TYPES = {2, 3, 4, 5, 6, 7, 12, 13}


# ---------------------------------------------------------------- graph prep

def prepare(model):
    """Standard GridSample, opset 16, onnxsim constant folding + shape inference."""
    for n in model.graph.node:
        if n.domain == "com.microsoft" and n.op_type == "GridSample":
            n.domain = ""
    bad = {n.op_type for n in model.graph.node if n.domain not in ("", "ai.onnx")}
    if bad:
        raise RuntimeError(f"unhandled custom ops: {sorted(bad)}")
    for o in list(model.opset_import):
        if o.domain == "com.microsoft":
            model.opset_import.remove(o)
        elif o.domain in ("", "ai.onnx"):
            o.version = max(o.version, TARGET_OPSET)
    try:
        model, ok = simplify(model)
    except RuntimeError:  # onnx-optimizer fusion pass crashes on some decoders
        model, ok = simplify(model, perform_optimization=False)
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
    """Replace the exported LayerNorm decomposition with a LayerNorm node.

    mean=ReduceMean(x,-1); d=x-mean; v=ReduceMean(d*d,-1); y=d/sqrt(v+eps)
    [; y=y*gamma; y=y+beta]
    """
    prod = {o: n for n in g.node for o in n.output}
    users = {}
    for n in g.node:
        for i in n.input:
            users.setdefault(i, []).append(n)
    attr = lambda n: {a.name: onnx.helper.get_attribute_value(a) for a in n.attribute}
    only = lambda v, op: len(users.get(v, [])) == 1 and users[v][0].op_type == op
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
        if not (rm2 and rm2.op_type == "ReduceMean" and attr(rm2).get("axes") == [-1]):
            continue
        pw = prod.get(rm2.input[0])
        if not (pw and pw.op_type == "Pow" and pw.input[0] == d and pw.input[1] in consts
                and float(consts[pw.input[1]]) == 2.0):
            continue
        x, mean = sub.input
        rm1 = prod.get(mean)
        if not (rm1 and rm1.op_type == "ReduceMean" and rm1.input[0] == x and attr(rm1).get("axes") == [-1]):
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


# ---------------------------------------------------------------- emitter

def ident(name, prefix="v_"):
    s = re.sub(r"\W", "_", name)
    if not s or s[0].isdigit() or keyword.iskeyword(s):
        s = prefix + s
    return s


class Emitter:
    def __init__(self, model):
        g = model.graph
        self.g = g
        self.consts = {i.name: numpy_helper.to_array(i) for i in g.initializer}
        for n in g.node:
            if n.op_type == "Constant":
                self.consts[n.output[0]] = numpy_helper.to_array(n.attribute[0].t)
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
        self.buffers = {}  # attr name -> (onnx name, np array)
        self.lines = []
        self.used = set()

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

    def buffer(self, v, array=None, suffix=""):
        key = (v, suffix)
        for attr, (onnx_name, arr, k) in self.buffers.items():
            if k == key:
                return f"self.{attr}"
        attr = ident(v + suffix, "c_")
        base, i = attr, 1
        while attr in self.buffers:
            attr = f"{base}_{i}"; i += 1
        self.buffers[attr] = (v + suffix, self.consts[v] if array is None else array, key)
        return f"self.{attr}"

    def ref(self, v):
        """Expression for an input tensor value."""
        if v in self.names:
            return self.names[v]
        c = self.const(v)
        if c is not None:
            if c.size == 1 and c.ndim <= 1 and c.dtype != np.bool_:
                return self.scalar(c)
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

    # -- main
    def emit(self):
        for n in self.g.node:
            if n.op_type == "Constant":
                continue
            fn = getattr(self, "op_" + n.op_type, None)
            if fn is None:
                raise NotImplementedError(f"no emitter for {n.op_type} ({n.name})")
            self.used.add(n.op_type)
            fn(n, {a.name: onnx.helper.get_attribute_value(a) for a in n.attribute})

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
    def op_Softmax(self, n, a): self.out(n, f"torch.softmax({self.ref(n.input[0])}, dim={a.get('axis', -1)})")
    def op_Identity(self, n, a): self.names[n.output[0]] = self.ref(n.input[0])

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
        self.out(n, f"{self.ref(n.input[0])}.to({TORCH_DTYPE[a['to']]})")

    def op_Clip(self, n, a):
        lo = n.input[1] if len(n.input) > 1 and n.input[1] else None
        hi = n.input[2] if len(n.input) > 2 and n.input[2] else None
        args = [self.ref(n.input[0])]
        for v, kw in ((lo, "min"), (hi, "max")):
            if v is not None:
                args.append(f"{kw}={self.ref(v)}")
        self.out(n, f"torch.clamp({', '.join(args)})")

    def op_Conv(self, n, a):
        w = self.ref(n.input[1])
        b = self.ref(n.input[2]) if len(n.input) > 2 and n.input[2] else "None"
        pads = a.get("pads", [0, 0, 0, 0])
        assert len(pads) == 4 and pads[0] == pads[2] and pads[1] == pads[3], f"asymmetric pads {pads}"
        self.out(n, f"F.conv2d({self.ref(n.input[0])}, {w}, {b}, stride={tuple(a.get('strides', [1, 1]))}, "
                    f"padding={(pads[0], pads[1])}, dilation={tuple(a.get('dilations', [1, 1]))}, groups={a.get('group', 1)})")

    def op_MaxPool(self, n, a):
        pads = a.get("pads", [0, 0, 0, 0])
        assert pads[0] == pads[2] and pads[1] == pads[3]
        self.out(n, f"F.max_pool2d({self.ref(n.input[0])}, kernel_size={tuple(a['kernel_shape'])}, "
                    f"stride={tuple(a.get('strides', [1, 1]))}, padding={(pads[0], pads[1])}, "
                    f"ceil_mode={bool(a.get('ceil_mode', 0))})")

    def op_Gemm(self, n, a):
        assert a.get("alpha", 1.0) == 1.0 and a.get("beta", 1.0) == 1.0 and not a.get("transA", 0)
        x = self.ref(n.input[0])
        if n.input[1] in self.consts:
            w = self.consts[n.input[1]]
            # F.linear wants [out, in]; MatMul-style weights are stored [in, out]
            wexpr = self.buffer(n.input[1]) if a.get("transB", 0) else self.buffer(n.input[1], np.ascontiguousarray(w.T), ".T")
        else:
            wexpr = self.ref(n.input[1]) if a.get("transB", 0) else f"{self.ref(n.input[1])}.T"
        b = "None"
        if len(n.input) > 2 and n.input[2]:
            c = self.const(n.input[2])
            assert c is None or c.ndim <= 1, "Gemm bias must be 1-D"
            b = self.buffer(n.input[2]) if c is not None and c.ndim == 1 else self.ref(n.input[2])
        self.out(n, f"F.linear({x}, {wexpr}, {b})")

    def op_LayerNorm(self, n, a):
        x, g, b = n.input
        c = self.shape[x][-1]
        gb = [self.buffer(v) if v else "None" for v in (g, b)]
        self.out(n, f"F.layer_norm({self.ref(x)}, ({c},), {gb[0]}, {gb[1]}, eps={a['epsilon']!r})")

    def op_Transpose(self, n, a):
        self.out(n, f"{self.ref(n.input[0])}.permute({', '.join(map(str, a['perm']))})")

    def op_Reshape(self, n, a):
        x, s = n.input
        if self.static(n.output[0]):
            self.out(n, f"{self.ref(x)}.reshape({tuple(self.shape[n.output[0]])})")
        elif self.ints(s) is not None:
            shp = self.ints(s)
            if 0 in shp:
                self.out(n, f"onnx_ops.onnx_reshape({self.ref(x)}, {shp})")
            else:
                self.out(n, f"{self.ref(x)}.reshape({tuple(shp)})")
        else:
            self.out(n, f"onnx_ops.onnx_reshape({self.ref(x)}, {self.ref(s)})")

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
        axes = self.ints(n.input[3]) if len(n.input) > 3 and n.input[3] else list(range(len(starts)))
        steps = self.ints(n.input[4]) if len(n.input) > 4 and n.input[4] else [1] * len(starts)
        assert None not in (starts, ends, axes, steps), "dynamic Slice"
        idx = [":"] * r
        big = 2 ** 62
        for s, e, ax, st in zip(starts, ends, axes, steps):
            assert st > 0, "negative Slice step"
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
            idx = self.buffer(i, np.where(c < 0, c + self.shape[x][ax], c).astype(np.int64), ".idx")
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
        x = self.ref(n.input[0])
        ax = a.get("axis", 0)
        if len(n.output) == 1:
            self.names[n.output[0]] = x
            return
        if sizes is None:
            dim = self.shape[n.input[0]][ax]
            sizes = [dim // len(n.output)] * len(n.output)
        names = [ident(o) for o in n.output]
        self.lines.append(f"{', '.join(names)} = torch.split({x}, {sizes}, dim={ax})")
        for o, nm in zip(n.output, names):
            self.names[o] = nm

    def _reduce(self, n, a, fn):
        axes = self._axes(n, a)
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
        assert not a.get("select_last_index", 0)
        self.out(n, f"torch.argmin({self.ref(n.input[0])}, dim={a.get('axis', 0)}, keepdim={bool(a.get('keepdims', 1))})")

    def op_Tile(self, n, a):
        reps = self.ints(n.input[1])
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
        if self.static(x):
            self.out(n, f"torch.tensor({self.shape[x]}, dtype=torch.int64)")
        else:
            self.out(n, f"torch.tensor({self.ref(x)}.shape, dtype=torch.int64)")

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
        assert not a.get("batch_dims", 0)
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
        mode = a.get("mode", b"bilinear")
        mode = mode.decode() if isinstance(mode, bytes) else mode
        pad = a.get("padding_mode", b"zeros")
        pad = pad.decode() if isinstance(pad, bytes) else pad
        assert mode in ("bilinear", "linear") and pad == "zeros", (mode, pad)
        self.out(n, f"onnx_ops.grid_sample({self.ref(n.input[0])}, {self.ref(n.input[1])}, "
                    f"align_corners={bool(a.get('align_corners', 0))})")


# ---------------------------------------------------------------- output

TEMPLATE = '''"""Plain-PyTorch version of {rel}.

Generated by onnx_to_torch.py from the ONNX graph (after onnxsim). Uses only
torch and onnx_ops.py. Weights: {weights} (state_dict keyed by the original
ONNX initializer names; Linear weights stored [out, in]).

Inputs : {inputs}
Outputs: {outputs}
"""
import torch
import torch.nn.functional as F
from torch import nn

import onnx_ops

# attribute name -> original ONNX initializer name
WEIGHT_NAMES = {names}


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


def generate(onnx_path, py_path, weights_path, rel, rewrites=()):
    import torch
    model = prepare(onnx.load(onnx_path))
    for rewrite in rewrites:
        if rewrite(model):
            model, ok = simplify(model, perform_optimization=False)  # refold, static shapes
            assert ok
    remove_dead_nodes(model.graph)
    em = Emitter(model)
    g = model.graph
    inputs = [i.name for i in g.input if i.name not in em.consts]
    for i in inputs:
        em.names[i] = ident(i)
    em.emit()
    outs = [em.ref(o.name) for o in g.output]
    sig = lambda v: f"{v.name}{em.shape.get(v.name)} {TORCH_DTYPE.get(em.dtype.get(v.name), '?').replace('torch.', '')}"
    buf_lines = [f"        self.register_buffer({attr!r}, torch.empty({tuple(arr.shape)}, dtype={TORCH_DTYPE[onnx.helper.np_dtype_to_tensor_dtype(arr.dtype)]}))"
                 for attr, (_, arr, _) in em.buffers.items()]
    src = TEMPLATE.format(
        rel=rel, weights=os.path.basename(weights_path),
        inputs=", ".join(sig(v) for v in g.input if v.name not in em.consts),
        outputs=", ".join(sig(v) for v in g.output),
        names="{\n" + "".join(f"    {k!r}: {v[0]!r},\n" for k, v in em.buffers.items()) + "}",
        input_list=inputs, output_list=[o.name for o in g.output],
        buffers="\n".join(buf_lines) or "        pass",
        args=", ".join(ident(i) for i in inputs),
        body="\n".join("        " + l for l in em.lines),
        ret="(" + ", ".join(outs) + ("," if len(outs) == 1 else "") + ")",
    )
    os.makedirs(os.path.dirname(py_path) or ".", exist_ok=True)
    with open(py_path, "w") as f:
        f.write(src)
    torch.save({onnx_name: torch.from_numpy(np.ascontiguousarray(arr)) for _, (onnx_name, arr, _) in em.buffers.items()},
               weights_path)
    return em, len(g.node)


def py_name(rel):
    """model_splitted/0.onnx -> model_splitted/block_00.py (importable names)."""
    d, b = os.path.split(rel[:-5])
    if b.isdigit():
        b = f"block_{int(b):02d}"
    b = b.replace(".", "_")
    return os.path.join(d, b)


def main():
    args = sys.argv[1:]
    rewrite_paths = []
    rest = []
    it = iter(args)
    for a in it:
        if a == "--rewrite":
            rewrite_paths.append(next(it))
        else:
            rest.append(a)
    rewrites = load_rewrites(rewrite_paths)
    src, dst, *only = rest
    files = only or sorted(os.path.relpath(os.path.join(dp, f), src)
                           for dp, _, fs in os.walk(src) for f in fs if f.endswith(".onnx"))
    for rel in files:
        base = os.path.join(dst, py_name(rel))
        try:
            em, n = generate(os.path.join(src, rel), base + ".py", base + ".weights.pt", rel, rewrites)
            print(f"GEN {rel} -> {py_name(rel)}.py  lines={len(em.lines)} buffers={len(em.buffers)} "
                  f"layernorm_fused={em.ln_fused} ops={sorted(em.used)}", flush=True)
        except Exception as e:
            import traceback
            print(f"FAIL {rel}: {type(e).__name__}: {e}", flush=True)
            traceback.print_exc(limit=4)


if __name__ == "__main__":
    main()
