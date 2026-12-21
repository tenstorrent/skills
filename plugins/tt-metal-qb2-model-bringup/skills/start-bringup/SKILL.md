---
name: start-bringup
description: Starts a bring-up of a Hugging Face model on this QB2 when the user asks for one ("bring up org/model"): finds the model's facts, agrees the run spec with the user (tt-metal, launch, budget, sizes, evals), and launches the run, in this session or detached in tmux. Not for the bring-up's own work once it runs.
---

# Start a bring-up

Paths below are relative to the plugin's folder, two levels up from this skill's folder.

## Setup
1. Find the model's official Hugging Face repo (with variants such as base or instruct, bf16 or fp8, take the one
   the card evaluates), its max context (`max_position_embeddings`, or the card's stated context if smaller), and
   the card's scores for the long evals (GPQA Diamond, SWE-bench Verified: card text and tables, eval metadata, the
   linked report) with where each was found. If the card reports another agentic eval instead of SWE-bench Verified
   (Qwen4's card lists DeepSWE v1.1), propose that one and take its score and setup from the card. Ask for the model's name only if the user gave none. Check the host:
   boards free, RAM available (not total; the board driver holds some), disk free against the weights plus ~150 GB.
   tt-metal: a checkout of `tenstorrent/tt-metal` in the current folder, its parent or `~/tt-metal` (its commit, age,
   whether built and clean); latest `main`'s commit; and, if the user can read `tenstorrent/agentic-models`, the
   `tt_metal`, `vllm_tt_plugin` and `vllm` pins in its `main`'s `pins.json`. Only read until the user confirms: no
   fetch, checkout or write in their checkout (`git ls-remote` for remote commits).
2. Draft the run spec: copy `run_spec.json` into the work dir; put the model's max context in place of 128K, also when it is larger (e.g. 1M), and
   each reference score as `{"score": X, "source": "...", "setup": "..."}` (`"card"` for one not found, which the
   run then looks for; `setup`: what the card's score was measured with, when known). Show it to the user in a short readable form, every setting with a few words on what it means, with the host
   state, the Hugging Face login command (with a leading `!`) if the host has no token file, and a link to each
   gated dataset the evals need whose terms the user must accept (GPQA; DeepSWE if used). For example:
   > **`org/name`** (revision `<commit>`, max context N) on this host (boards free, X of Y GB RAM available, Z TB
   > disk free). Run spec, reply "go" or what to change:
   > - tt-metal: your checkout `~/tt-metal` (`<commit>`, 3 days old, built, clean): default · latest `main`
   >   (`<commit>`): recommended · agentic-models pin (`<commit>`, its date, with its vllm-tt-plugin and vLLM):
   >   recommended for agentic-models development. (No checkout: "your checkout: not found"; one with uncommitted
   >   changes: "your checkout: uncommitted changes"; either way latest `main` is the default. No access to
   >   agentic-models: "agentic-models pin: no access".)
   > - launch: in-session: default (you see it work; needs auto mode; it stops if this session closes) · detached: its
   >   own session with a watcher, outlives logout, restarts itself
   > - budget 48 h
   > - decode: batch 1 and 32 at 4K, 32K and N · prefill 4K, 32K, N · accuracy against fp32 at 32K and beyond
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
   user confirms it. (For a detached run, `launcher/prep.sh` may start earlier, once the model and tt-metal are
   agreed: it does not depend on the rest.)
5. In-session: go on as in "Running in-session" below. Detached (scripts in `launcher/`, details in its README):
   write `run.env` (with `RUN_SPEC` naming the spec, `PROMPT_EXTRA` the prompt addition if any, and the checkout as
   `CHECKOUT` or the commit as `TT_METAL_REF`; with the agentic-models pin, its vllm-tt-plugin commit and vLLM
   version go in the prompt addition), run `prep.sh`, wait for it, and run `launch.sh` when the logins are in,
   without asking again. If prep or launch fails, read the output, fix what you can and rerun; ask only if you
   cannot. Then tell the user where the run is, how to attach, where its hourly progress lines go, with the command
   to follow them, the path written out in full (e.g. `tail -f /path/to/work/runs/<run>/PULSE`), when the budget
   ends, and where the report will be (`models/autoports/<model>/REPORT.md`, with the spec next to it). Then stay on
   as in "Supervising (detached)" in `launcher/README.md`.

## Running in-session (the default)
No scripts: once the user confirms, you are the run. Without asking again:
- Get the agreed tt-metal ready with what the host has, adding what is missing: the user's checkout on a new branch
  `bringup-<run>` (not over uncommitted changes), or a clone at the agreed commit; built, its Python env, the
  weights, and a short device test that opens the boards. Run long steps in the background. `launcher/prep.sh`
  shows one way, including tt-metal's dev container on a host without build tools.
- Write the spec with `started_at` (UTC now) to `bringup/run_spec.json` in the checkout, and copy
  `launcher/run_cost.py` next to it.
- Set yourself an hourly check in this session (a session-scoped scheduled prompt): hours used of `budget_hours`
  since `started_at`, the status line, a one-line update to the user, and going on with the next item if you had
  stopped.
- Tell the user the run starts now, where the report will be, and that they can stop it any time; then take
  `prompt.md` as your brief, with the model in place of HF_MODEL and the agreed additions, and follow it.
At the budget, or when the user asks you to stop, wrap up as `launcher/session.sh stop` asks the run to, and write `COST.md`
with `python3 bringup/run_cost.py --checkout <the folder this session started in>` (it reads that folder's
transcripts from `started_at` on). Nothing restarts this session if it exits: `claude --continue` resumes it.
