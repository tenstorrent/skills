---
name: speed
description: "Decode and prefill rooflines per chip (DRAM floor and utilization per decode step, FPU floor and utilization per prompt length, per-part floors) and how to build and close the gaps: each decode layer (and prefill as far as it pays) as one fused program designed for its floor, overlap inside it, profile, bound an idea before building it, rebuild a stage far from its floor. Use when designing the model, building or speeding up decode or prefill, when filling the speed numbers, when you need a measured QB2 hardware number (DRAM and NoC rates, FPU cycles, program gaps, collectives), and when estimating hours."
---

# Speed: decode and prefill

## Roofline: the number to report and to maximize
Measured QB2 numbers for the floors (DRAM rates, FPU cycles, program gaps, collectives) are in
`${CLAUDE_SKILL_DIR}/hardware.md`.
- DRAM floor per step = bytes each chip must read per step ÷ 512 GB/s (nominal per chip). Bytes: every dense weight
  at its stored dtype (block-float exponents included), the routed and shared experts the batch actually touches (at
  batch > 1 the union over users, from real routes, not uniform), the LM head, and KV or state reads at the context.
  Compute it and measure the step at each batch size and each context in run_spec.json (`decode_contexts`): KV reads
  grow with context, so the floor does too. Count per chip under the real sharding.
- DRAM utilization = DRAM floor ÷ measured step time. Report it per batch size and context next to ms per step; a
  batch that does not fit at a context is replaced by the largest that fits. The best sustained read rate measured
  on QB2 is ~475–480 GB/s (93% of 512), so ~0.9 is about the practical top.
- Per part (each stage of a fused layer, or each program): measured time, its own DRAM time (its bytes ÷ 512 GB/s),
  the gap in µs.
- Floors for one stage: `max(DRAM, L1, NoC, matmul, Ethernet)` with each resource at its peak; parts on different
  resources overlap, parts on the same resource add. Launch and dispatch are not in it; eltwise, reduce and
  pack/unpack have no term, so classify them by ablation. A measurement below a floor means the measurement or the
  byte count is wrong.

## Prefill roofline
- Prefill is compute-bound at long prompts. FPU floor for a prompt of L tokens = the busiest chip's tile matmuls ×
  cycles per tile at the fidelity used ÷ (matmul cores × clock). An [M,K]×[K,N] matmul has (M/32)·(K/32)·(N/32) tile
  matmuls; count every projection, the routed experts' share of tokens, and attention (grows with L²). FPU cycles
  per tile and the core cap are in hardware.md; read the clock (AICLK) from tt-smi.
- FPU utilization = FPU floor ÷ measured prefill time. Report seconds and FPU utilization at each length in
  run_spec.json (`prefill_lengths`; skip lengths above the model's context), next to tokens/s.
- At short chunks the weights may not amortize: the floor is then the larger of the FPU floor and the weight bytes
  read per chunk ÷ 512 GB/s. With routed experts, each expert sees about chunk × top-k ÷ experts tokens per chunk.
- Served agent prompts are mostly a cached prefix plus a short suffix: also time a chunk of a few hundred to a few
  thousand tokens starting at each decode context; its floor is weight bytes plus KV read at that start.

## Build: one fused program per layer
- Build each decode layer as one program from the start, designed for its floor: between programs no work can
  overlap.
- Prefill the same way as far as it pays: measure each stage against its FPU floor at the served chunk sizes and fuse
  where the boundaries cost.
- The gain comes from what one program allows: reading the next stage's activation-independent weights early on
  cores idle in the current stage; keeping data in L1 and reading it in place; handing tiles to the next stage as
  they are produced instead of at a barrier; running independent stages on separate cores at the same time. A stage
  boundary still costs about a microsecond, so design for few of them.
- Before building a layer, draw it as a dependency graph: per stage its bytes, cores, compute, and when its inputs
  exist (routed expert weights only after the router). The fused layer's floor is the larger of its DRAM time and
  its non-overlappable critical path.
- Before designing, look in tree for a decode layer already built as one program with a similar structure, e.g.
  `models/demos/deepseek_v3_b1/fused_ops/decoder_block` (attention, MoE) or
  `models/autoports/zai_org_glm_5_3_flash/tt/mk_layer.py` (linear attention with recurrent state). Use them for ideas
  only: they are not necessarily near their floors; judge your layer by its own floor, not by them.
- On one core the compute helpers occupy all three compute RISCs, so compute phases on the same core run one after
  another; overlap comes from the data-movement RISCs or other cores.
- A tile with fewer than 32 rows costs proportionally less FPU time, down to 8 rows: a batch-1 matmul on full 32-row
  tiles does ~4× the needed math.
- The device profiler keeps ~125 zones per RISC and drops the rest silently; inside a big fused program use your own
  per-core timestamps at stage boundaries.
- Circular buffers: one producer and one consumer each; pushes over one cycle must sum to the capacity exactly, or
  the pointer walks into neighbouring L1; broken buffer rules hang or give silent wrong data. A program has a fixed
  number of buffer ids (64 on Blackhole): in a big fused program, reuse them by stage lifetime.

## Method
- A gain from an isolated test counts only once it shows in the traced step with the server's launch settings.
- Board clocks can drop under load (hardware.md): check before trusting a timing.
- Profile the whole traced step at served settings. Look first for fast paths that are switched off (a fused op
  disabled by a flag, async decode off, prefix reuse broken).
- Check core balance: slowest core's span over the median above ~1.3× is a work-distribution problem. Ablate
  cumulatively (full / no compute / no data movement / sync only), stubbing the payload, never the synchronization.
- A fused layer within ~1.05× of its full floor (DRAM, compute and critical path), or a stage within ~1.1× of its
  own floor, is done; work the next-largest gap.

## A stage far from its floor
Rebuild it inside the fused program: a golden test on the model's exact shapes; its floor, stage split, cores,
buffers and L1 budget on paper; two or three variants each micro-benchmarked; swap in and pass served-check. Worth
it only on the critical path with measured headroom.

## Worth building early
- A platform probe (minutes on a free board): DRAM read rate by reader count and NoC, gap between programs, cost of
  a stage boundary, all-reduce time by payload over Ethernet, matmul tiles per second per core. Its numbers are the
  floors' inputs.
- A roofline script: byte count per chip per step from the weights and config, then floor and utilization from a
  measured time, per batch size and context, and per prefill length.

## Hours (measured; plan in agent-hours, not a person's)
| | Hours |
|---|---|
| One attempt (an idea taken to kept or reverted, with its tests), median / 90th percentile | 0.5 / 1.5 |
| A new custom kernel, typical / larger (expert layout, fused attention prologue, one-program all-reduce, device sampler) | ~1 / 2.5–3 |
| A whole decode layer as one fused program, first correct version | ~3–4 |
| A platform probe (DRAM rate, program gap) | ~0.2 |
