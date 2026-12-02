"""EXAMPLE rewrite: fixed-shape replacement for a data-dependent selection.

Not applied by default. Use it as a template for a model's own rewrite:
    onnx_to_torch.py --rewrite examples/static_selection_rewrite.py SRC DST

A rewrite module defines `rewrite(model) -> int` that edits the (prepared) onnx ModelProto in place and
returns how many patterns it changed; the converter re-simplifies the graph when the count is non-zero.
It must be proven exact against the original dynamic behaviour (see references/converter-guide.md).
"""
import numpy as np
import onnx


def rewrite(model):
    """Rewrite a score-based line selection to fixed shapes.

    The export keeps the lines whose max sigmoid score is > 0.5 via
    NonZero -> Transpose -> GatherND, pads them to K = #kept, and builds a key
    padding mask arange(K) >= #kept for a later cross-attention. Using all
    N lines as keys and masking the unselected ones instead gives the same
    attention output (masked keys contribute exp(-inf) = 0) with K fixed at N.
    Also fixes the K = 0 case, where the export's Reshape reads the size 0 as
    "copy input dim" and produces a wrongly shaped key tensor.
    Returns the number of NonZero nodes rewritten.
    """
    g = model.graph
    nzs = [n for n in g.node if n.op_type == "NonZero"]
    if not nzs:
        return 0
    prod = {o: n for n in g.node for o in n.output}
    users = {}
    for n in g.node:
        for i in n.input:
            users.setdefault(i, []).append(n)
    shapes = {v.name: [d.dim_value for d in v.type.tensor_type.shape.dim]
              for v in list(g.value_info) + list(g.input) + list(g.output)}
    rename = {}
    extra_nodes, extra_inits = [], []
    for k, nz in enumerate(nzs):
        mask = nz.input[0]
        (n_lines,) = shapes[mask]
        (tr,) = users[nz.output[0]]
        assert tr.op_type == "Transpose", tr.op_type
        gnds = users[tr.output[0]]
        assert gnds and all(u.op_type == "GatherND" for u in gnds)
        for gnd in gnds:  # take every line instead of the kept ones
            rename[gnd.output[0]] = gnd.input[0]
        # K = max_b(#kept) feeds Range(0, K, 1) and the pad-size Sub
        rngs = [n for n in g.node if n.op_type == "Range"]
        assert len(rngs) == 1
        rng = rngs[0]
        kname = rng.input[1]
        kconst = onnx.numpy_helper.from_array(np.array(n_lines, dtype=np.int64), f"static_map_K_{k}")
        extra_inits.append(kconst)
        rename[kname] = kconst.name
        # padding mask arange(K) >= #kept  ->  line not kept
        (ge,) = [u for u in users[rng.output[0]] if u.op_type == "GreaterOrEqual"]
        not_mask = f"static_map_not_kept_{k}"
        extra_nodes.append(onnx.helper.make_node("Not", [mask], [not_mask], name=f"StaticMapNot_{k}"))
        rename[ge.output[0]] = not_mask
    for n in g.node:
        for j, i in enumerate(n.input):
            while i in rename:
                i = rename[i]
            n.input[j] = i
    for o in g.output:
        assert o.name not in rename
    # insert the Not nodes right after the node producing their mask
    nodes = []
    for n in g.node:
        nodes.append(n)
        for e in extra_nodes:
            if e.input[0] in n.output:
                nodes.append(e)
    del g.node[:]
    g.node.extend(nodes)
    g.initializer.extend(extra_inits)
    return len(nzs)
