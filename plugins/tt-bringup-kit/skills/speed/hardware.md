# Hardware: QB2 (4× Blackhole p300c), measured

Starting points, not limits: re-measure what your model depends on. Measured Nov–Dec 2026.

A QB2 is two p300c cards with two Blackhole chips each: tt-smi lists four chips, the mesh is 1×4, and the two chips
of a card share a reset.

## DRAM and NoC
- 512 GB/s nominal per chip, 8 DRAM banks. Best sustained read rate ~475–480 GB/s (93%), reached with ~24–33 reading
  cores, about one reader per bank next to it; 110 reading cores got ~350–380 GB/s. More reads in flight per core
  made it slower, not faster.
- NOC0 is the slower half for weight reads; splitting weights about 2:1 over NOC1:NOC0 helped.
- A weight stream running beside a compute stage slowed that stage by 20–50%.

## Compute
- FPU cycles per 32×32 tile matmul: 16 / 32 / 48 / 64 at LoFi / HiFi2 / HiFi3 / HiFi4. Tiles with fewer rows cost
  proportionally less down to 8 rows. Read the clock (AICLK) from `tt-smi`; check it under load.
- Matmul may use at most 110 cores per chip (di/dt limit). L1 is 1.5 MB per core, ~1.33 MB usable once the dispatch
  ring is reserved.

## Programs, dispatch, collectives
- Gap between consecutive programs ~0.5 µs once the kernel-config ring is enlarged by 32 KB; with the default ring a
  large program waited 6–24 µs for its setup. Launch of a large multi-stage program ~9 µs.
- A barrier between stages inside one program: 0.72–0.86 µs.
- A stock CCL op has a ~6 µs floor; an all-reduce cost 18–23 µs whatever its payload. Own fabric kernels were
  cheaper.

## Prefetcher
- The DRISC tensor prefetcher needs board firmware ≥ 19.12. On 19.13.1 it streamed 274 GB/s and hid almost none of
  the work beside it: not useful as is. The worker-core prefetcher streams ~155 GB/s.
