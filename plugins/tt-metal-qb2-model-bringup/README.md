# tt-metal-qb2-model-bringup

A Claude Code plugin, readable by other coding agents (`hosts.md`), that brings a Hugging Face model up on a Tenstorrent QB2 (four Blackhole chips) in tt-metal,
unattended and against a time budget. The run writes the model's own fused decode and prefill programs and their
kernels in `models/autoports/<model>`, serves it through vLLM, and checks accuracy against fp32 and evals against the
model card. It steers speed by the hardware's floors; how close a run gets depends on the model (the pull request that
added the plugin lists results).

```mermaid
flowchart LR
  U[You ask for a model] --> S[Your session drafts the run spec with you]
  S -->|in-session, default| I[Your session readies tt-metal and runs the bring-up, hourly line]
  S -->|detached| P[prep.sh, then a run session in tmux]
  W[Watcher every 5 min: restart, hourly PULSE line, stop at the budget] -.-> P
  I --> O
  P --> O
  O[Model folder with REPORT.md, run_spec.json and COST.md]
```

**How it differs from `tt-model-bringup`.** `tt-model-bringup` is the staged workflow, run in a session with stage
acceptance criteria. This plugin hands a whole bring-up to one Claude session against a budget: you agree a run spec
(tt-metal, budget, batch sizes and contexts, evals, the speed target), and the run works in your session by default,
or detached in tmux with a watcher that keeps it alive and stops it at the budget. Decode is judged by its DRAM utilization: the share of the time a decode step would take if
the chips only read the weights and cache it needs, at 512 GB/s per chip. The two plugins are independent.

**Where changes go.** The run writes its fused programs and kernels in `models/autoports/<model>`; the kernels are
C++ files that tt-metal compiles at run time. It may also change tt-metal elsewhere; a change to tt-metal's own C++
needs a rebuild, which the launcher's tt-metal checkout allows. Nothing stops it from doing so: there is no setting to
keep a run inside the model folder. `launcher/prep.sh` builds its own tt-metal checkout for the run; running it in an
already-built image has not been tried.

- `prompt.md` and `run_spec.json`: the brief and the run spec (defaults; agreed with you per run).
- `skills/`: what the run loads when it needs it (speed, accuracy, serving, evals, device jobs, ttnn traps).
- `skills/start-bringup`: the setup: the run spec chat with you, and the default in-session run.
- `launcher/`: the scripts for a detached run in tmux, with its watcher (details in `launcher/README.md`).

## Start a bring-up
Install it from the marketplace with `/plugin install tt-metal-qb2-model-bringup --marketplace tenstorrent/skills` (Claude Code
2.1.275 or later). Other agents: `hosts.md` says how each loads the kit, works without asking, resumes and counts
cost; in-session works with any of them, the detached launch with Claude Code only. The steps below run from a copy of the plugin's folder.

1. **On the QB2 host**, get the plugin into a folder of its own:
   ```
   git clone --depth 1 https://github.com/tenstorrent/skills.git /tmp/skills
   cp -r /tmp/skills/plugins/tt-metal-qb2-model-bringup ~/tt-metal-qb2-model-bringup
   ```
2. **Open Claude Code in that folder** (`cd ~/tt-metal-qb2-model-bringup && claude`) and ask it to bring up a model, e.g.
   "Bring up Qwen/Qwen4-35B-A3B" (or type `/tt-metal-qb2-model-bringup:start-bringup Qwen/Qwen4-35B-A3B`). It
   follows the `start-bringup` skill: finds the model's max context and the card's
   scores, checks the host, drafts the run spec with you, shows the full setup, and starts the run when you confirm.
3. **Leave it.** By default the run works in your session (keep it open, in auto mode) until its budget ends (48 h
   by default), posting an hourly line. With launch `detached` it runs in its own tmux session; your session tells
   you where the hourly progress line is (follow it with `tail -f`), deals with anything that needs attention, and
   gives you a summary at the end. The run writes its status line and results to `REPORT.md` in its model folder and commits.

Nothing to install: the launcher loads the plugin into the run (`--plugin-dir`). Needed on the host: Claude Code
logged in (the run uses your session's login), a Hugging Face login (`hf auth login`; accept the GPQA dataset's terms
on its page), git, Docker for SWE-style evals; for the detached launch also tmux, jq and user lingering (`sudo loginctl
enable-linger $USER`) so the run outlives your logout. Each run gets its own work folder, so its Claude memory and history start empty; a new
plugin folder per version does the same for your session.

If `claude` is not found, start it as `~/.local/bin/claude` (or `export PATH=$HOME/.local/bin:$PATH`); if it is not
installed, use the official installer (https://claude.com/claude-code), not pip.

## What you set
The setup session does the lookups and proposes defaults; you confirm or change them. It finds the model's official
Hugging Face repo, its max context and the card's scores (with where it found each, and which agentic eval the card
reports: DeepSWE here, SWE-bench Verified where the card has it), checks the host (boards free, RAM,
disk), drafts the run spec and shows it, for example:

```
Qwen/Qwen4-35B-A3B (revision abc123, max context 1M) on this host (boards free, 249 GB RAM available, 1.7 TB disk free).
Run spec, reply "go" or what to change:
- tt-metal: your checkout ~/tt-metal (def5678, 3 days old, built, clean): default · latest main (abc1234):
  recommended · agentic-models pin (3717862, 17 Nov, with its vllm-tt-plugin and vLLM): recommended for
  agentic-models development
- launch: in-session: default · detached: its own session with a watcher, outlives logout
- budget 48 h
- product: 4 users at once, each up to 1M; text, images and video; tool calls and reasoning with its off switch
- decode: batch 1 and 4 at 4K, 32K and 1M · prefill 4K, 32K, 1M · accuracy against fp32 up to 1M
- speed target: decode at 40% of its DRAM floor (batch 1, 32K); no long evals before it, or half the budget
- evals: GPQA-10 and two DeepSWE tasks as checks; GPQA-198 and DeepSWE (113 tasks) after the speed work, against
  GPQA Diamond 86.9% and DeepSWE 61.8% (both from the model card, which lists no SWE-bench score)
- the run: this session's model and effort (detached: Claude Opus 5.5, medium effort, this session's Claude login)
```

Reply "go", or change anything: a shorter budget, a longer context, other evals.
It shows what changed and asks you to confirm the full setup before anything starts. If the host has no Hugging Face
login it gives the command, and it links any gated dataset whose terms you must accept.

The settings behind it, in two files:

The **run spec** (`run_spec.json`; copy it and name your copy in `RUN_SPEC`):

| Setting | What it does | Default |
|---|---|---|
| `budget_hours` | the run's time; at the budget it gets an hour to wrap up | 48 |
| `product` | what is served: `seats` users at once, each up to `max_context`; `inputs` and `api` (`"checkpoint"`: every input the checkpoint takes, the API its chat template defines) | 4 seats, the model's max context |
| `batch_sizes` | batch sizes whose decode is measured | 1 and `seats` |
| `decode_contexts`, `prefill_lengths` | contexts and prompt lengths measured (the setup puts the model's max context in place of 128K) | 4K, 32K, 128K |
| `accuracy_long` | longest context checked against fp32 | the model's max context |
| `dram_util_target` | the speed target (utilization, batch, context); long evals start once it is reached, or at half the budget | 40%, batch 1, 32K |
| `short_evals`, `long_evals` | evals run as checks, and after the gate | GPQA-10 and SWE short; GPQA-198 and SWE-100 |
| `reference_scores` | scores to compare against, with source and setup; `"card"` makes the run look for them | `"card"` |

The **run environment** (`launcher/run.env`, from `run.env.example`): `RUN` (name), `HF_MODEL` and `HF_REVISION`,
`CHECKOUT` (an existing tt-metal checkout, used at its HEAD) or `TT_METAL_REF` (branch, tag or commit of a fresh clone),
`WORK` (one folder per run), `RUN_SPEC`, `PROMPT_EXTRA` (a file of your own requests appended to the prompt),
`RUN_MODEL` and `RUN_EFFORT` (default `claude-opus-5-5`, `medium`). Used by the detached launch only; in-session needs no settings file.

## While it runs
In-session (the default): your session posts an hourly line; stop it by asking. Detached:
- Follow the hourly line in `$WORK/runs/$RUN/PULSE` (`tail -f`). Anything that needs you goes to `ATTENTION`, which your
  setup session handles and reports.
- Stop it any time with `bash $WORK/runs/$RUN/session.sh $WORK/runs/$RUN stop`: the run gets about 7 minutes to free the
  boards and update `REPORT.md`.
- At the end the model folder holds `REPORT.md` (status, speed, accuracy, evals, hours) and the spec; `COST.md` has
  the token cost.

## Models brought up so far
GLM-4.7-Flash, Qwen3.8-Flash-Next, Hy4-flash-FP8, Qwen4-35B-A3B (two runs) and Inkling 2 Mini, with pre-release
versions of this plugin. The pull request that added the plugin lists their measured speed and evals.
