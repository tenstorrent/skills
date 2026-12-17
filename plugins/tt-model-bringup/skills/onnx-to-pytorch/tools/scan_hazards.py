"""Build small synthetic ONNX files with known hazards and run the converter's --scan (and one normal run) on them.

usage: scan_hazards.py WORKDIR     (needs onnx + numpy; writes WORKDIR/hz/*.onnx; prints the scan reports)
Files: supported ones must scan clean (Conv1d, uneven Split via num_outputs, Pad, BatchNormalization, Dropout); hazards must be reported with
node/op/attribute/value (auto_pad, asymmetric pads, MaxPool dilations, Gemm transA, TopK sorted=0, Resize cubic, AveragePool, Neg, custom domain).
Exit status is 0 when every file is classified as expected (clean vs gap), 1 otherwise.
"""
import os
import subprocess
import sys

import numpy as np
import onnx
from onnx import TensorProto as TP, helper as h, numpy_helper as nh

HERE = os.path.dirname(os.path.abspath(__file__))
rng = np.random.default_rng(0)


def f32(*s):
    return rng.standard_normal(s).astype(np.float32)


def model(nodes, ins, outs, inits=(), opset=18, extra_opsets=()):
    g = h.make_graph(nodes, "g", [h.make_tensor_value_info(n, TP.FLOAT, s) for n, s in ins],
                     [h.make_tensor_value_info(n, TP.FLOAT, s) for n, s in outs], list(inits))
    m = h.make_model(g, opset_imports=[h.make_opsetid("", opset)] + list(extra_opsets))
    m.ir_version = 10
    return m


def build(d):
    M = {}
    W = nh.from_array(f32(4, 3, 3), "w")
    M["ok_conv1d"] = (model([h.make_node("Conv", ["x", "w"], ["y"], pads=[1, 1], name="conv1d")], [("x", [1, 3, 16])], [("y", [1, 4, 16])], [W]), True)
    M["ok_split_uneven"] = (model([h.make_node("Split", ["x"], ["a", "b", "c"], axis=1, num_outputs=3, name="split7")], [("x", [1, 7, 4])],
                                  [("a", [1, 3, 4]), ("b", [1, 3, 4]), ("c", [1, 1, 4])]), True)
    pads = nh.from_array(np.array([0, 0, 1, 2, 0, 0, 1, 2], np.int64), "pads")
    M["ok_pad_reflect"] = (model([h.make_node("Pad", ["x", "pads"], ["y"], mode="reflect", name="pad_r")], [("x", [1, 2, 5, 5])], [("y", [1, 2, 7, 10])], [pads]), True)
    bn = [nh.from_array(f32(3), "s"), nh.from_array(f32(3), "b"), nh.from_array(f32(3), "m"), nh.from_array(np.abs(f32(3)) + 0.5, "v")]
    M["ok_batchnorm"] = (model([h.make_node("BatchNormalization", ["x", "s", "b", "m", "v"], ["y"], name="bn1")], [("x", [1, 3, 4, 4])], [("y", [1, 3, 4, 4])], bn), True)
    M["ok_dropout"] = (model([h.make_node("Dropout", ["x"], ["y"], name="drop")], [("x", [2, 5])], [("y", [2, 5])]), True)
    M["gap_conv_auto_pad"] = (model([h.make_node("Conv", ["x", "w"], ["y"], auto_pad="SAME_UPPER", name="conv_same")], [("x", [1, 3, 16])], [("y", [1, 4, 16])], [W]), False)
    M["gap_conv_asym_pads"] = (model([h.make_node("Conv", ["x", "w"], ["y"], pads=[0, 2], name="conv_asym")], [("x", [1, 3, 16])], [("y", [1, 4, 16])], [W]), False)
    M["gap_maxpool_dilation"] = (model([h.make_node("MaxPool", ["x"], ["y"], kernel_shape=[2, 2], dilations=[2, 2], name="mp_dil")],
                                       [("x", [1, 1, 8, 8])], [("y", [1, 1, 6, 6])]), False)
    M["gap_gemm_transA"] = (model([h.make_node("Gemm", ["x", "g"], ["y"], transA=1, name="gemm_ta")], [("x", [3, 2])], [("y", [2, 4])], [nh.from_array(f32(3, 4), "g")]), False)
    M["gap_topk_unsorted"] = (model([h.make_node("TopK", ["x", "k"], ["v", "i"], sorted=0, name="topk_us")], [("x", [2, 6])],
                                    [("v", [2, 3])], [nh.from_array(np.array([3], np.int64), "k")]), False)
    M["gap_resize_cubic"] = (model([h.make_node("Resize", ["x", "", "sc"], ["y"], mode="cubic", name="rs_cubic")], [("x", [1, 1, 4, 4])], [("y", [1, 1, 8, 8])],
                                   [nh.from_array(np.array([1, 1, 2, 2], np.float32), "sc")]), False)
    M["gap_avgpool_neg"] = (model([h.make_node("AveragePool", ["x"], ["a"], kernel_shape=[2, 2], name="avgp"), h.make_node("Neg", ["a"], ["y"], name="neg1")],
                                  [("x", [1, 1, 4, 4])], [("y", [1, 1, 3, 3])]), False)
    M["gap_custom_domain"] = (model([h.make_node("MyOp", ["x"], ["y"], domain="com.example", name="custom1")], [("x", [2, 2])], [("y", [2, 2])],
                                    extra_opsets=[h.make_opsetid("com.example", 1)]), False)
    for k, (m, _) in M.items():
        onnx.save(m, os.path.join(d, k + ".onnx"))
    return {k: v[1] for k, v in M.items()}


def main():
    if len(sys.argv) != 2:
        print(__doc__)
        return 2
    d = os.path.join(sys.argv[1], "hz")
    os.makedirs(d, exist_ok=True)
    expect_clean = build(d)
    bad = 0
    for k, clean in expect_clean.items():
        p = subprocess.run([sys.executable, "-I", os.path.join(HERE, "onnx_to_torch.py"), "--scan", d, k + ".onnx"], capture_output=True, text=True)
        out = p.stdout + p.stderr
        status = "clean" if p.returncode == 0 else "gaps"
        ok = (p.returncode == 0) == clean
        bad += not ok
        print(f"===== {k}.onnx: expected {'clean' if clean else 'gaps'}, scan exit {p.returncode} ({status}) -> {'as expected' if ok else 'UNEXPECTED'}")
        print(out.rstrip())
        print()
    print("===== normal run (not --scan) on gap_conv_auto_pad.onnx: must stop loudly and write nothing usable")
    p = subprocess.run([sys.executable, "-I", os.path.join(HERE, "onnx_to_torch.py"), d, os.path.join(sys.argv[1], "hz_out"), "gap_conv_auto_pad.onnx"], capture_output=True, text=True)
    print((p.stdout + p.stderr).rstrip())
    print(f"exit {p.returncode}")
    bad += p.returncode == 0
    print(f"\n{'ALL CLASSIFIED AS EXPECTED' if not bad else f'{bad} UNEXPECTED'}")
    return 1 if bad else 0


if __name__ == "__main__":
    sys.exit(main())
