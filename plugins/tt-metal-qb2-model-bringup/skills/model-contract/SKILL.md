---
name: model-contract
description: "States what the TT model and generator must provide for the vLLM TT plugin: required calls, model_capabilities, max_device_top_k, prefill rows at absolute positions, last-token logits, traced token-in/token-out decode, every batch size, max context; plus sampler traps (slow argmax path, seeds, batch invariance). Use when designing the generator or sampler, before freezing its API."
---

# Model contract

The pinned plugin checkout is the authority; its docs change between versions, so read them there.

## Where the interface is written
- Plugin: `docs/MODEL_INTERFACE.md` and the pages it links (execution, capabilities, lifecycle, decode reload), plus
  the plugin's `tests/tt`. A plain text model needs `initialize_vllm_model`, `prefill_forward`, `decode_forward`,
  `allocate_kv_cache` (or `allocate_kv_cache_per_layer`), and for the default warmup `warmup_model_prefill` and
  `warmup_model_decode`.
- Common sampler: `models/common/sampling/`.
- Trace rules for the decode loop (persistent inputs, `tt_out_tok`, warmup before capture, the allocation tracker):
  ttnn-traps. Resumed and unaligned prefill: ttnn-traps.

## What the served path needs
- `model_capabilities` on the adapter class and on the instance, even if empty: admission accepts it missing, but
  runtime sampling reads the dictionary directly.
- `max_device_top_k` set to the sampler's real bound. A sampled request with `top_k` above it goes to host sampling
  with a full-logits readback, and the plugin does not check the value you declare. The stock common sampler is
  correct only for `top_k` ≤ 32.
- One `prefill_forward` call carries rows of different lengths, each with an absolute start and end, computing
  `tokens[start:end]` at absolute cache and RoPE positions. Prefix-cache hits, chunked continuations and preemption
  resumes all go through it. Any prompt length up to the supported context: pad, mask and slice inside the model.
- Prefill returns only the last-token logits; read back only the last logits tile.
- Decode is traced token in to token out on device: the sampler writes the next token into the persistent decode
  input, position and RoPE state advance on device, the page table is re-uploaded only when it changed, and there is
  no host work between steps beyond the token the caller reads.
- Every batch size in run_spec.json through the same calls; no batch-1 assumption in cache, page tables, positions or
  sampling.
- The context the HF config advertises, unless weights, KV and persistent buffers do not fit device DRAM; then the
  largest that fits, sized from free DRAM measured after load, recorded with the reason.

## Known traps
- The common sampler's force-argmax path is the slow one (about 7× slower); keep it off.
- Sampler randomness: two device-sampler bugs garbled served output: unseeded requests reused a frozen random state,
  and seeds above 2^24 broke. Test unseeded and large-seed requests.
- A prefill precision change can break resumed equals full prefill with a correct cache (packer L1 accumulation
  did). Rerun the resume check after any prefill precision or config change.

