"""Probe: does torch.erf's FIRST call in a process deviate from fp64 erf? Run it several times in fresh processes (the deviation is intermittent).
Seen on the validation host: first call max abs error vs math.erf in fp64 ~2.4e-4 in 1 of 3 processes, every later call 5.8e-8. ORT's Erf on the
same input (new sessions, 4 runs) was always 5.8e-8. So the intermittent side is TORCH, not ORT; warm up the torch model once (verify.py does).
usage: python torch_erf_first_call_probe.py   (needs torch, numpy)"""
import numpy as np, torch, math, sys
rng=np.random.default_rng(0)
x=(rng.standard_normal((197,3072))).astype(np.float32)
ref=np.vectorize(math.erf)(x.astype(np.float64))
tx=torch.from_numpy(x)
print("threads",torch.get_num_threads())
for i in range(5):
    print(i, np.abs(torch.erf(tx).numpy()-ref).max())
tx2=torch.from_numpy(x.copy())
print("fresh copy", np.abs(torch.erf(tx2).numpy()-ref).max())
