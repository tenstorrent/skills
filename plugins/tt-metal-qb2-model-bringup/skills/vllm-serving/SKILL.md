---
name: vllm-serving
description: "Explains how a TT model plugs into vllm-tt-plugin with upstream vLLM: where the interface is documented, adapter registration, the capabilities that set served speed (async decode, prefix caching, batched prefill, decode buckets, KV pool), sampling caps, server flags and parsers, known plugin defects. Use when writing tt/generator_vllm.py, launching the server, or when served output or speed differs from the generator's."
---

# vLLM serving

The contract is in the plugin checkout; read it at the commit you install, since names move between revisions. What
the model and generator provide is in model-contract; served speed and checks are in served-speed and served-check;
cache, prefill and trace mechanics are in ttnn-traps.

## Where the interface is
- Stack: the standalone `tenstorrent/vllm-tt-plugin`, with the upstream vLLM version its `docs/install-vllm-tt.sh`
  names. The old `tenstorrent/vllm` fork and its bundled plugin are not the stack; keep them out of `PYTHONPATH`.
  Record the plugin and vLLM commits.
- Plugin docs: the README (configuration, KV cache capacity, operational constraints, registering models, sampling
  limits, request seeds) and `docs/` (`MODEL_INTERFACE.md`, `MODEL_CAPABILITIES.md`, `MODEL_EXECUTION.md`,
  `SCHEDULING.md`, `DECODE_RELOAD_CONTRACT.md`). Declare only the `model_capabilities` keys your pinned plugin
  documents.
- Adapters to start from: `tech_reports/LLMs/vLLM_integration.md` and the QB2 adapters in tree (e.g.
  `models/demos/qwen38_27b_qb2/tt/generator_vllm.py`).
- Until the model runs, build and test the adapter and server on a stand-in (an in-tree QB2 model, or your adapter
  over a small random-weight model), so serving is ready when the fused model is.
- The plugin's `tests/tt` suite runs against a live server (`VLLM_TT_PLUGIN_ROOT`, the server's interpreter): a
  cheap sampling and correctness smoke test.

## Registration
- Select the adapter with `TT_MODEL_CLASS_OVERRIDES="TT<Arch>=models.autoports.<model>.tt.generator_vllm:<Class>"`
  or an `EXTRA_MODELS_DIR` bundle with `vllm_metadata.json`. If the architecture has a built-in class, it serves
  silently unless the override applied: check for `Applied TT_MODEL_CLASS_OVERRIDES: <arch> -> <target>` in the
  engine subprocesses too.
- Registering under your own architecture name (`--hf-overrides` with `architectures`, plus the override) avoids
  vLLM paths for that architecture that will not start on TT.

## Capabilities that set served speed
- **Async decode.** Split `decode_forward(..., read_from_device=False)`, `read_decode_output(..., async_read=True)`,
  `process_decode_output_host(...)`; declare `supports_async_decode=True`; launch with `--async-scheduling`. vLLM
  submits step N+1 before token N reaches the host, so `start_pos` lags the device by one on steady steps
  (`DECODE_RELOAD_CONTRACT.md`): keep token and position on the device and derive page-table redirects from the
  device-side position.
- **Served step against the generator's step.** When much slower: host sampling, per-step input or page-table
  copies, blocking replay, or sync decode.
- **Decode buckets.** Declare `tt_supported_decode_batch_sizes`; otherwise decode pads to `max_num_seqs`.
- **Prefix caching.** Declare `supports_prefix_caching`, launch with `--enable-prefix-caching`. A hit arrives as
  `start_pos` at the cached length (block-aligned, at most `prompt_len - 1`), on the same path as a chunked
  continuation or a preemption resume. Prove it with continuation logits against a full prefill on long text, plus
  a control without the cached prefix that must differ. Read the server log: some plugin revisions disable prefix
  caching for sliding-window configs, or trim the block table below `cdiv(max_model_len, block_size)`; both are
  plugin defects.
- **Recurrent or linear-attention state** (Mamba, GDN, conv windows). KV blocks cannot rebuild it at `start_pos`, so
  reuse prefixes in the model (state snapshots or parked slots), decide the match before the first chunk is
  computed, and key state by request and token prefix: the plugin may move a request between rows.
- **Batched prefill.** The plugin passes every admitted request in one `prefill_forward` call; a per-row loop reads
  all weights once per row (gpt-oss batches rows of equal padded length). A burst above `max_num_batched_tokens`
  (2048 by default for `vllm serve`) is split into chunks with host sampling of the intermediate ones.
- **KV pool.** Sized from the model class's `get_max_tokens_all_users`, not from profiled memory: set it from the DRAM
  you measure as free.

## Sampling
- The device sampler draws from 32 candidates per user; the cap sits in the model (`max_device_top_k`), the
  plugin's `format_sampling_params` and the C++ op. Raising only some emits ids from outside the candidates.
- One request above the cap, or with an option the device sampler lacks (the README's sampling limits), moves that
  step's whole batch to the host sampler and shifts others' seeded streams.
  `generation_config.json` defaults apply to every request, so a default `top_k` above 32 puts the whole recipe on
  the host (README "Default top-k for device sampling" has the fix; record it).
- The plugin does not log host-sampled steps; log one line per step from the adapter to count them.
- Seeds arrive as signed 64-bit; the device sampler converts them (model-contract).

## Server launch
- TT options go in `--additional-config '{"tt": {...}}'` (not `--plugin-config`). QB2's mesh name is `P300x2`.
- Set `TT_METAL_TRACE_ALLOC_TRACKING=1` before ttnn is imported; warm up and capture over the cache vLLM allocated
  (ttnn-traps).
- `VLLM_SERVER_DEV_MODE=1` exposes `POST /reset_prefix_cache` for cold-against-warm comparisons.
- Reasoning and tool models need the reasoning parser, the tool-call parser, the chat template and
  `--enable-auto-tool-choice`. If the pinned vLLM has none for this model, they are model code: write them in the
  model folder (`--tool-parser-plugin`). Check them through the API (served-check), not with one call.
- After a crash, stop this run's leftover `EngineCore` and `vllm.entrypoints` processes; they hold the boards even
  after `tt-smi -r`.

## Changing the plugin
- Fix what the model owns (sampling features, cache or position handling, trace defects) in the model or generator.
- Edit the plugin only where it breaks its own documented contract: read its `AGENTS.md`, keep the change
  model-independent, add a regression test, commit locally, list it in REPORT.md. Defects seen: replacement blocks
  appended in reverse order on a preemption resume, and the two prefix-caching defects above.
