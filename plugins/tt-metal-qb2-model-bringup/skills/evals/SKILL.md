---
name: evals
description: "Runs and reads GPQA and SWE-bench Verified against the model card: short and long evals, recommended task lists and what to expect from each eval (tokens, caps, times), the card's score and setup and how to match it (SWE network, sampling, thinking, caps), auditing fetched fixes, the reply log, scanning and triaging failures, Docker and disk limits. Use before the first eval, when planning eval time, after each eval, and when a score differs from the card."
---

# Evals

The evals measure served speed and accuracy against the card; they are not where speed is won.

## Task lists and sizes
- `${CLAUDE_SKILL_DIR}/tasks.json` recommends GPQA-10, the short SWE tasks and SWE-100, drawn to match each
  benchmark's difficulty mix, which keeps runs and models comparable. Whatever lists you use, fix them before the
  first eval and reuse them for every recheck. GPQA-198 is GPQA Diamond in full.
- A 10-task score has a 95% interval of about ±25–30 points and cannot compare with the card; GPQA-198 (about ±6)
  and SWE-100 (about ±10) can. Report every score with its interval next to the card's value, and per difficulty
  level.
- What to expect (levels, tokens per task, caps, times): `${CLAUDE_SKILL_DIR}/facts.md`.

## Short and long evals
- Short (minutes to an hour), in the card's setup: GPQA-10's long, concurrent answers show broken serving within
  minutes and serve as the regression check (served-check). The easy SWE task checks the mechanics (harness,
  container, tool calls, verifier); the hard one shows whether the model makes a reasonable long agentic attempt.
- Long (hours each, the device serving throughout): GPQA-198 and SWE-100 give the scores against the card and catch
  rare serving faults. Run them on the product's server (seats, context, flags); their scores belong to the setup
  they ran on, and faster serving shortens them. Before starting one, estimate its wall time from tokens per task
  (facts.md) and your measured served tokens/s and concurrency; record it next to the actual.
- SWE-10 (the first 10 of SWE-100) is a cheap look before the other 90; far below the card's rate points to a
  problem at long context, which is a defect (accuracy skill).

## Reference score and its setup
- `reference_scores` in run_spec.json holds the scores to compare against and their source, found at setup or given
  by the user; "card" means find it as below. Either way, record the setup it was measured in.
- Search before deciding there is none: the card text and tables, eval-results metadata, appendix images, the linked
  technical report, blog and GitHub README.
- Record per benchmark: score and source; harness and agent; thinking mode and whether preserved; sampling; max new
  tokens; turn and time limits; network; task set. Run the closest config and list every remaining difference; a
  gap between different setups says nothing about the port.

## SWE-bench setup
- Network in task containers: open, unless the card states otherwise. Open is the default of the SWE-bench images,
  mini-SWE-agent, SWE-agent and Harbor; blocking it gives falsely low scores.
- Open network can also inflate scores (an agent installs a newer release or fetches the upstream fix). Audit every
  solved trajectory for `git fetch/pull/clone`, curl or wget to GitHub, and installs of the task's own package;
  count a solve that used a fetched fix as a failure; report raw and audited scores.
- SWE-bench Verified, 500 tasks (Harbor `swebench-verified`), images built after SWE-bench v4.1.0 (older images let
  `git log --all` show the fix). Record the image tag and the agent's step limit.
- Host limits: Docker's default address pool allows about 31 bridge networks (one per trial); SWE images fill disk;
  check free RAM and disk for the agent count.

## Before the first eval: the reply log
The server's response log is the one place every reply survives (lm_eval keeps only the final answer;
mini-SWE-agent drops capped replies). Turn it on and check that one short request's body, token counts and finish
reason are there, and that streaming is not buffered. Join replies to tasks by response id.

## After an eval
- Score a reasoning model by its final answer: a harness parser that cannot read past the reasoning scores the
  parser. A task that did not run (setup timeout, N/A) counts as failed.
- Scans (a script): answers cut at the output cap, garbled or foreign text and stray tokens, fetched fixes. If your
  cap is below the card's, rerunning capped answers at the card's cap is a fix, not a new setup.
- What scans cannot classify can go to small fresh-context subagents, one per failed or flagged task, returning a
  verdict (progressing, looping, garbled, stalled, coherent but wrong, infrastructure) with the quote that shows it.
  A capped reply is not a loop unless it repeats.
- Garbled text, loops or hangs are anomalies: served-check, then the accuracy skill's fp32 comparison.
- Size the agent count from the KV pool.

## Worth building early
- An eval launcher that pins server and harness flags (the card's sampling, max new tokens, network, task list) and
  writes them next to each result; results from different flags are not comparable. If the card's top_k exceeds
  the device bound, widen the device sampler rather than the recipe.
- The scan and fetch-audit script above.
