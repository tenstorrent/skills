---
name: ttnn-traps
description: "Lists non-obvious ttnn and tt-metal failure causes on Blackhole, as symptom then fix: trace capture errors, paged-attention reads past the page table, static CB overlapping live L1, the 11-wide worker grid in SDPA and CCLs, semaphore L1, large mesh uploads stalling, matmul accumulation defaults, tooling quirks. Use when a device run fails, hangs, gives NaN or garbage, or numbers drift without an obvious cause."
---

# ttnn traps (reference)

Symptoms whose cause is not in the API docs. Check an entry against your checkout before relying on it.

- **"Writes are not supported during trace capture", or garbage from the second served request.** Something compiled
  or allocated after capture. Integer arguments (slice bounds, pad amounts, chunk offsets, page-table widths) and
  the KV-cache shape are part of the program key. Warm up the whole generator over the cache the server uses, use
  finite length buckets, and call `set_program_cache_misses_allowed(False)` around capture so the error names the
  op.
- **Buffers that outlive their trace corrupt only when served.** Run the served path once with
  `TT_METAL_TRACE_ALLOC_TRACKING=1` (see
  `tech_reports/AdvancedPerformanceOptimizationsForModels/TraceCorrectness.md`).
- **`close_mesh_device` hangs** after an exception skipped `end_trace_capture`: use try/finally.
- **NaN or garbage at some positions in paged attention.** Paged SDPA rounds its read window up to the chunk and
  follows the page table past its end. Keep the window inside the table and pad the attention page table with a
  valid page id.
- **Resumed or unaligned prefill differs from a fresh one.** Use `rotary_embedding_hf` rather than the legacy
  `rotary_embedding`, and keep SDPA chunk sizes fixed; re-check after any precision or SDPA config change.
- **"Static CB end overlaps live L1".** The CB sizes in the op's program factory add up to the reported difference:
  shrink the block or chunk, or free a buffer earlier. Persistent L1 of one module can overlap another's transient
  buffers, so modules can pass alone and fail together.
- **Async CCL deadlock or CB clash with "Allocating semaphores in L1".** Open the mesh with `l1_small_size=24576`
  when async CCLs or global semaphores run.
- **Wrong results from user 8 on, or a first CCL call wrong on some ranks.** The Blackhole worker grid is 11 wide;
  SDPA decode places reducers with `% grid_size.x`, and CCL workers sit at x = 8–10. Use 11-wide grids and allocate
  semaphores over `compute_with_storage_grid_size()`.
- **`ttnn.from_torch(..., mesh_mapper=...)` of a large tensor never returns.** Convert with `device=None`, then
  `ttnn.to_device`.
- **PCC ~1 per op but top-1 low overall.** Matmul's default `fp32_dest_acc_en=False` and norms without a compute
  config give small uniform gain errors; a least-squares gain check beside PCC finds them.
- **NaN from padding rows.** Zero the padding and select instead of multiplying by a mask.
- **A kernel edit has no effect.** The op may compile a `*_metal2` fork; the JIT cache's kernel names show which
  source ran.
- **Profiler "markers dropped" or "Device data missing".** Raise `--op-support-count` or read the profiler between
  phases; profile a reduced model.
- **A loader stalls at 100% CPU with no I/O**: a tensor-cache file truncated by a killed process.
- **tt-metal's pre-commit hooks rewrite files and abort the first commit.** Commit again; do not `--amend`.
