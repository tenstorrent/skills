---
name: served-speed
description: "Makes served decode and eval wall time fast: async decode, no recompute of cached prompt chunks, a device sampler covering the harness's top_k, a KV pool sized for the concurrency the evals need, prefix reuse; and accounts for eval time from server logs and metrics (cached tokens, preemptions, host gap). Use once served, when evals run slow or the served step is slower than the generator's, and before long evals."
---

# Served speed

Eval wall time is set mostly by serving. Find where it goes by accounting (below), not from scores.

## Checklist
- Async decode (`--async-scheduling` and the model declaring support); synchronous decode adds a host gap to every
  served step. Prove it with served-check's probe (requests arriving and finishing at different steps).
- Chunked prefill must not recompute: a follow-up prompt extending a cached conversation must not compute its first
  chunk and throw it away.
- The device sampler covers the harness's sampling; otherwise every token is sampled on the host (vllm-serving,
  Sampling).
- KV pool: before the long evals, check how many requests it can hold as their answers grow, and how many are worth
  running. Where it keeps users waiting, try to grow it.
- Prefix reuse on: in SWE, more than 90% of prompt tokens should come from the cache; server flags pinned and
  recorded; a server time limit longer than the longest eval.

## Timing traps
- Served speed holds only for the server's exact launch settings; measurement-only flags in them change it.
- A speed client that sends an option the device sampler lacks (e.g. `min_tokens`) measures the host path.

## Accounting (after each served eval)
- From the server log: tokens/s per user and in total, prefill share of device time, prompt tokens recomputed, host
  gap per step. Report them next to the benchmark decode and prefill numbers (speed skill).
- Cached prompt tokens per request: `usage.prompt_tokens_details.cached_tokens` (vLLM needs
  `--enable-prompt-tokens-details`); preemptions: `vllm:num_preemptions_total` on `/metrics`. A model keeping its
  own session cache with vLLM prefix caching off reads 0 cached tokens: take the reused count from its own counters.
