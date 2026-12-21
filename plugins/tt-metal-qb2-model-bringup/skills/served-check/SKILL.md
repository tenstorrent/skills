---
name: served-check
description: "Checks the served path for bugs that pass offline tests: a minutes-long determinism probe with long, concurrent, staggered generations, a replay of recorded agent trajectories, batched equals solo, session reuse equals cold prefill, the product's API and load (tools, reasoning, inputs, sampling options, runaways, seats at max context), and served GPQA-10 as a short eval and regression check. Use once served, when served output is garbled, loops or hangs, and before keeping a kernel, precision or serving change."
---

# Served check

Some bugs show only when served, under concurrent long generations, and pass every offline check (L1 buffers
outliving their trace, races in fused kernels and collectives, hangs at batch > 1).

## Probe (minutes, against the last build you kept)
The first time, also compare served output against the generator's.
- ~10 concurrent greedy requests with staggered arrivals and finishes, some generating 10K+ tokens, one a ~30K-token
  prompt continued as a session; token ids compared with the accepted build. Use settings where each request's
  result does not depend on what else is in the batch (fixed-order reductions), so a mismatch means a bug.
- A replay of a few agent trajectories recorded in the short SWE tasks, through the server, teacher-forced: top-1
  and KL per token against the accepted build.
- Batched equals solo with more than four users; session reuse equals a cold prefill.
- Async decode on, as served; a hang watchdog.

## The product's API and load (before the long evals)
- Tool calls and reasoning through chat completions and responses, streaming and not, against varied and strict
  schemas; the reasoning switches and effort values the template defines; each input type, alone and mixed with
  text.
- Each sampling option as one request among plain ones: what it costs every seat.
- Runaway generations at high concurrency with no `max_tokens`.
- `seats` users at `max_context`, with preemption; non-finite logits end a request with an error, never a token.
- The long evals are hours of served traffic: watch the server through them for crashes, stalls and errors.

## Served GPQA-10 as the regression check
- Read its replies with the evals skill's scans. Garbled text, a loop or a hang is a regression; a lower score alone
  is not.

## Worth building early
- A one-command served check: start the server, run the probe and the replay, stop it and free the boards.
- A corruption catcher: a serving-like schedule offline (prefills between decode steps, many slots), checking every
  chip's output each step, with an in-trace copy of the suspect output so a wrong result can be told from a later
  overwrite.
