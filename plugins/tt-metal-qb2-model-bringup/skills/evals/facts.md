# Eval facts

What to expect from these evals, to plan time and read results. Sizes vary a lot by model (answer length, agent
steps).

## Task lists and levels
- `tasks.json` holds recommended lists: GPQA-10, the short SWE tasks (easy, hard), SWE-100 (its first 10 are
  SWE-10). They were drawn once to match each benchmark's difficulty mix (GPQA-10 also its domain mix).
- GPQA Diamond: two expert validators rate each question (`Question Difficulty_EV_1/_EV_2`): easy undergraduate 52,
  hard undergraduate 62, hard graduate 82, post-graduate 1 (mean of the two ratings). Domains: chemistry 93, physics
  86, biology 19.
- SWE-bench Verified: `difficulty` per task: <15 min fix 194, 15 min – 1 hour 261, 1–4 hours 42, >4 hours 3.
- Harder levels take more tokens and are solved less often, on both benchmarks; on GPQA the domain matters as much
  as the level (table below).

## Per task
Typical values from earlier runs; your model's short evals give its real numbers.

| | GPQA Diamond | SWE-bench Verified (mini-SWE-agent) |
|---|---|---|
| Model calls per task | 1 | median ~45, p90 ~100, up to a few hundred |
| Largest KV one request holds | prompt (~220) + answer: median ~15K, p90 ~50K, a few up to the cap | the agent's context at its biggest call: median ~50K, p90 ~75K, max ~100K |
| Prompt tokens per task | ~220 | median ~1M, p90 ~4M summed over calls (each re-sends the conversation); ~97% from the prefix cache, the rest new to prefill, much more when the cache evicts |
| Output tokens per task | median ~9–16K, p90 ~40–50K | median ~13K, p90 ~33K; a few hundred per call |

By level, median / p90 per task. GPQA: all 198 questions on GLM-4.7-Flash and Nemotron-3.5-Lightning. SWE: 1,645
mini-SWE-agent trajectories over six models, which differ about 2× (median output 8K–20K).

| GPQA level | Output, GLM | Output, Nemotron |
|---|---|---|
| easy undergraduate | 8K / 49K | 2.5K / 34K |
| hard undergraduate | 15K / 43K | 7K / 40K |
| hard graduate | 22K / 51K | 18K / 42K |
| chemistry · physics · biology (medians) | 31K · 7K · 6K | 24K · 2.4K · 4K |

| SWE level | Output | Prompt, summed over calls | Model calls |
|---|---|---|---|
| <15 min | 10K / 26K | 0.6M / 2.4M | 38 / 77 |
| 15 min – 1 hour | 13K / 31K | 0.9M / 3.4M | 44 / 103 |
| 1–4 hours | 19K / 46K | 1.5M / 5.6M | 54 / 119 |
| >4 hours (4 tasks) | 22K / 36K | 3.6M / 7.5M | 110 / 181 |

## Caps
- GPQA: with the card's output cap, almost every answer finishes on its own; one that reaches the cap is usually a
  repetition loop, not an answer that needed more room.
- SWE: the agent's wall-time limit is the cap that bites; per-call output caps rarely do. Timeouts are mostly on
  harder tasks; check whether a timed-out agent was still progressing before raising the limit.

## Time
- 10 tasks: GPQA-10 about 30–60 min, SWE-10 one to a few hours; much longer points to serving (served-speed).
- GPQA-198: about 5–13 h on a 1x4 QB2. SWE-100: about 9 h to more than a day. Both are set by serving: per-user
  decode speed and how many requests the KV pool holds.
- GPQA is decode-bound (long answers at the served batch), and its wall time is set by the longest answers. SWE
  speed is set by prefix reuse and KV pool size (long, growing prompts).
- Server start: minutes with warm weight and kernel caches; the first start takes longer.
- Estimate before starting: output tokens for the task list (table above, or your short evals) ÷ the served tokens/s
  you measured at the concurrency the KV pool allows; for SWE add the new prefill tokens ÷ your prefill rate.
