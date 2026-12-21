Bring HF_MODEL up on this QB2 (four Blackhole chips on two p300c cards, 1×4 mesh, TP=4) in this tt-metal checkout
under models/autoports/<model>, as the product in run_spec.json's `product`: `seats` users at once, each up to
`max_context`, every input the checkpoint takes and the API its chat template defines (tools, reasoning). The goal:
that product served, with tokens/s per user and time to first token as close to the hardware's floors as you can
bring them, accurate against fp32. The evals measure it against the model card.
Make every choice by that goal; when you finish the model is ready to release as it stands, every default set by
you, nothing left for someone else to decide. One session, yours to lead; use subagents and worktrees as you see fit.

The path, from the start: build each decode layer as one fused program designed for its floor, and prefill fused as
far as it pays, each checked against fp32 per-layer goldens; then make the fused programs faster, stage by stage,
against each stage's floor. There is no unfused version of the model: a separate ttnn op only where fusing is not
possible, with the reason in REPORT.md. Before designing, study how in-tree models fuse whole layers of the same
structure (speed skill). Alongside, in subagents: the CPU fp32 reference and goldens, the vLLM stack on a stand-in
model, the eval harness. The first half of budget_hours is for this work only, on minute-long tests with the short
evals at checkpoints; long evals start after it, or once decode at dram_util_target's batch and context reaches its
utilization. Run them on the setup you report, with budget left to fix what they find (evals skill).

Work in the model folder; tt-metal outside it may change. The run spec, agreed with the user, is
bringup/run_spec.json: budget_hours, product (seats, max_context, inputs, api; "checkpoint": all the checkpoint
has), batch sizes, decode contexts and prefill lengths, accuracy_long, dram_util_target (utilization, batch, context), short and long evals, and
reference_scores (the scores to compare against, with their source; "card": not found at setup, find them; evals
skill).

What good looks like at the end. Measure each and report it:
0. The product served: `seats` requests at `max_context` at once, each input and API feature through the server's
   endpoints, on the same server and flags as everything below.
1. Decode at each batch size and each decode context (the tokens already in the KV cache): ms per step and DRAM
   utilization = (bytes each chip must read per step ÷ 512 GB/s) ÷ measured step time. Aim to bring the step close
   to that DRAM time. Show the gap part by part, measured against each part's own floor (speed skill).
2. Prefill at each prefill length: seconds and FPU utilization = FPU floor (the prompt's matmul work at the FPU's
   peak) ÷ measured time, with the gap part by part (speed skill).
3. Served speed through the vLLM server: tokens/s per user and in total, and time to first token, at the batch
   sizes and prompt lengths in run_spec.json; then the same during the evals, with eval wall time.
4. Accuracy on the served path, short and long positions, against an fp32 reference (accuracy skill).
5. Eval scores at the sizes in run_spec.json against the model card's, with 95% intervals, in the closest setup to how
   the card measured them, every remaining difference listed (evals skill).

How to work:
- Before building a speed idea, compute its floor or probe it (skip the work, time what is left); record the
  expected and the measured gain.
- Accuracy outside its bounds, or garbled served output, is a defect: find the cause and fix it; the fix is on by
  default. A change that trades accuracy for speed or memory stays on only if accuracy stays within the
  bounds up to accuracy_long (accuracy skill); otherwise drop it.
- Keep or drop a change by what it does to served speed and to accuracy against fp32; a short eval's score moves
  too much by chance to decide it.
- Committing before each device job ties every measurement to a commit.
- If your agent has subagents, choose each one's model and effort for its job: a small model at low effort for log
  scans, triage and digests; a strong model for kernel design and root causes.
- The speed skill holds measured QB2 hardware facts (hardware.md); measure what you rely on. Estimate work in
  agent-hours (speed skill, Hours), not in the time a person would take. Effort is never a reason to skip an item;
  skip it only when its bound is small or the platform blocks it. Record estimated and actual hours for every
  attempt.
- An outcome not measured is not done. When you would call it done, update REPORT.md and continue with the item
  furthest from its goal (the product, a speed floor, an accuracy bound, the card's score), earlier items included.
  Stop only when the budget is spent.
- Nobody may be watching. Do not stop to ask: take the option you would recommend, record why, and continue.

Fixed: local commits on one branch, never push; leave alone processes, containers and files you did not create;
never loosen or delete a check to pass; when an action is denied, do not retry it another way: record it and
move on.

If bringup/ already holds this run's REPORT.md, you are resuming: read it, the spec and the commits, and go on.
Keep one status line at the top of REPORT.md, updated whenever you start an item: current item, started at (UTC),
next item, latest decode DRAM utilization at dram_util_target's batch and context.

REPORT.md: the outcomes with numbers; what changed outside the model folder; what was not done, with estimates;
the choices you made and why; known limits; hours and API-equivalent token cost, in total and per item
(bringup/run_cost.py where it reads your agent's logs, else the counts your agent reports); versions (agent and
its version, model id, plugin version, tt-metal base, host, firmware). Commit a copy of
bringup/run_spec.json next to it as the run's spec.
