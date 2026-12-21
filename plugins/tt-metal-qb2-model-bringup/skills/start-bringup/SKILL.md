---
name: start-bringup
description: "Starts a bring-up of a Hugging Face model on this QB2 when the user asks for one ('bring up org/model'): finds the model's facts, agrees the run spec with the user (tt-metal, launch, budget, sizes, evals), and launches the run, in this session or detached in tmux. Not for the bring-up's own work once it runs."
---

# Start a bring-up

Paths below are relative to the plugin's folder, two levels up from this skill's folder.

## Setup
1. Find the model's official Hugging Face repo (with variants such as base or instruct, bf16 or fp8, take the one
   the card evaluates), its max context (`max_position_embeddings`, or the card's stated context if smaller), and
   the card's scores for the long evals (GPQA Diamond, SWE-bench Verified: card text and tables, eval metadata, the
   linked report) with where each was found. If the card reports another agentic eval instead of SWE-bench Verified
   (Qwen4's card lists DeepSWE v1.1), propose that one and take its score and setup from the card. The product:
   the inputs the checkpoint takes (its processor and vision or audio config), the API its chat template defines
   (tool calls, reasoning and its switches), and whether the pinned vLLM has parsers for them. Ask for the model's
   name only if the user gave none. Check the host: boards free, RAM available (not total; the board driver holds some), disk free against the weights plus ~150 GB.
   tt-metal: a `tenstorrent/tt-metal` checkout in the current folder, its parent or `~/tt-metal`; latest `main`; and,
   if the user can read `tenstorrent/agentic-models`, the pins in its `main`'s `pins.json`. Read only until they
   confirm: no fetch or checkout in their checkout (`git ls-remote` for remote commits).
2. Draft the run spec: copy `run_spec.json` into the work dir; put the model's max context in place of 128K
   (`product.max_context`, the contexts, `accuracy_long`), also when it is larger (e.g. 1M); make `batch_sizes` 1
   and `product.seats`; and
   each reference score as `{"score": X, "source": "...", "setup": "..."}` (`"card"` for one not found, which the
   run then looks for; `setup`: what the card's score was measured with, when known). Show it to the user in a short readable form, every setting with a few words on what it means, with the host
   state, the Hugging Face login command (with a leading `!`) if the host has no token file, and a link to each
   gated dataset the evals need whose terms the user must accept (GPQA; DeepSWE if used). Every setting has a
   default: ask only "go" or what to change, never for a choice. For example:
   > **`org/name`** (revision `<commit>`, max context N) on this host (boards free, X of Y GB RAM available, Z TB
   > disk free). Run spec, reply "go" or what to change:
   > - tt-metal: your checkout `~/tt-metal` (`<commit>`, 3 days old, built, clean): default · latest `main`
   >   (`<commit>`): recommended · agentic-models pin (`<commit>`, its date, with its vllm-tt-plugin and vLLM):
   >   recommended for agentic-models development. (Or "your checkout: not found" or "uncommitted changes", and
   >   latest `main` is the default; "agentic-models pin: no access".)
   > - launch: in-session: default (you see it work; it must work without asking; it stops if this session closes) ·
   >   detached (Claude Code only): its own session with a watcher, outlives logout, restarts itself
   > - budget 48 h
   > - product: 4 users at once, each up to N; text and images (the checkpoint's inputs); tool calls and reasoning
   >   with its off switch (the chat template's API)
   > - decode: batch 1 and 4 at 4K, 32K and N · prefill 4K, 32K, N · accuracy against fp32 up to N
   > - speed target: decode at 40% of its DRAM floor (batch 1, 32K); no long evals before it, or half the budget
   > - evals: GPQA-10 and two SWE tasks as checks; GPQA-198 and SWE-100 after the speed work, against GPQA Diamond
   >   X% and SWE-bench Verified Y% (where each was found)
   > - the run: this session's model and effort (detached: Claude Opus 5.5, medium effort, this session's Claude login)
3. Iterate with the user until they are happy. Put each request where it fits the bring-up best: a setting in the
   spec when one holds it. An eval the plugin does not know (e.g. DeepSWE in place of SWE) goes in the spec too: its
   name in the eval lists, and under `reference_scores` its score, source and setup (version, task set, harness,
   network as the benchmark sets it), facts only, no instructions. Only what the spec cannot hold becomes a short
   addition to the run's prompt, written as the run needs it (rephrase and
   merge the user's words as you see fit, keeping their intent). Show what changed after each round. Recommend a
   reboot or a cleanup only when RAM or disk is short; never ask for a token's value (the user logs in).
4. Before anything starts, show the full setup the run will get: the spec as it stands, the additional prompt text
   (or "none"), and model, revision, tt-metal (commit, or the checkout), launch and work dir. Go on only when the
   user confirms it.
5. In-session: as below. Detached: follow `launcher/README.md`, with the checkout as `CHECKOUT` or the commit as
   `TT_METAL_REF` (the pin's vllm-tt-plugin and vLLM go in the prompt addition), without asking again.

## Running in-session (the default)
No scripts: once the user confirms, you are the run. Without asking again:
- Get the agreed tt-metal ready with what the host has, adding what is missing: the user's checkout on a new branch
  `bringup-<run>` (not over uncommitted changes), or a clone at the agreed commit; built, its Python env, the
  weights, and a short device test that opens the boards (`launcher/prep.sh` shows one way).
- Write the spec with `started_at` to `bringup/run_spec.json` in the checkout; copy `launcher/run_cost.py` next to it.
- Check the budget against `started_at` whenever you start an item. If your agent can schedule, also an hourly
  check: budget used, status line, a one-line update to the user, and going on if you had stopped (`hosts.md`).
- Take `prompt.md` as your brief, with the model in place of HF_MODEL and the agreed additions.
At the budget, start nothing new; work already started may finish. Update REPORT.md and commit, write `COST.md`
(`hosts.md`; in Claude Code `python3 bringup/run_cost.py --checkout <the folder this session started in>`), and in
the final summary list what is still running (subagents, background commands, device jobs), what each is, and that
the user can ask you to stop it; update the report when they end. When the user asks you to stop, stop all of it and
free the boards. The run's state is in its files, so if this session exits a new one in the checkout, told to resume
the bring-up, picks it up from them (`hosts.md`).
