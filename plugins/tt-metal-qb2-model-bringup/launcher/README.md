# Launcher

A bring-up runs by default in-session: in the setup session itself ("Running in-session" below), with no scripts.
These scripts are for the detached launch: they prepare a QB2 host and start the bring-up in its own tmux session with a
watcher, on the host they run on (start the setup Claude session on that host). Not part of the plugin; the run
reads none of these files.

## Steps
1. `cp run.env.example run.env` and fill it in; for other run settings, copy `../run_spec.json`, edit it and name
   it in `RUN_SPEC`.
2. Logins: Hugging Face if its token file is missing (`hf auth login`; accept the GPQA dataset's terms on its page).
   The run uses the Claude login of the session that runs `launch.sh`.
3. `./prep.sh run.env`, once per host (30–60 min, in the background): build and weights; ends with `PREP_DONE` or
   `FAILED` in `$WORK/prep.log`. Rerun after a fix; done steps are skipped. A host without build tools (clang-20,
   cmake, ninja) needs nothing extra: prep builds inside tt-metal's dev container, and the run works inside it.
4. `./launch.sh run.env`: lists what is missing; otherwise starts the run and, once it works, the watcher. Attach
   with `TMUX_TMPDIR=$WORK/runs/$RUN/tmux tmux attach -t $RUN`. Enable linger (`sudo loginctl enable-linger
   $USER`) so both outlive logout.

## Who does what (detached)
- **The user** talks only to the setup session: agrees the run spec, follows the hourly lines in `PULSE` if they
  like, and gets a final summary. Nothing waits for them.
- **The setup session** (the Claude session the user asked for the bring-up, on the host): finds the model's facts,
  agrees the spec, preps and launches; then stays on as the run's supervisor: deals with everything in `ATTENTION`
  and summarises the result (relays the hourly lines too, if the user asks). It does not steer the run's work.
- **The run**: the bring-up's own Claude session in tmux, started with the prompt and the plugin; it writes its status
  line and results to `REPORT.md` and commits. It never sees the launcher.
- **The watcher** (`watch.sh`, plain shell, every 5 min, no model): restarts Claude with its history if it exits or
  its tmux session is lost (3 times in all); types one line into the run when it is idle at its prompt with nothing
  running, when it has stalled for an hour, or when a long eval starts before the gate; never answers a dialog;
  writes one line per hour to `$WORK/runs/$RUN/PULSE` (status line, last commit, tokens so far) and anything the
  setup session must deal with to `ATTENTION`; at the budget, stops the run with an hour to wrap up and writes
  `COST.md`.
The checkout is marked as trusted in the Claude config before each start, so no folder-trust dialog appears.

## For an agent doing the setup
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
2. Draft the run spec: copy the plugin's `run_spec.json` into the work dir; put the model's max context in place of 128K, also when it is larger (e.g. 1M), and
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
   user confirms it. (`prep.sh` may start earlier, once the model and tt-metal are agreed: it does not depend on the
   rest.)
5. In-session: go on as in "Running in-session" below. Detached: write `run.env` (with `RUN_SPEC` naming the spec,
   `PROMPT_EXTRA` the prompt addition if any, and the checkout as `CHECKOUT` or the commit as `TT_METAL_REF`; with
   the agentic-models pin, its vllm-tt-plugin commit and vLLM version go in the prompt addition), run `prep.sh`,
   wait for it, and run `launch.sh` when the logins are in, without asking again. If prep or launch fails, read the
   output, fix what you can and rerun; ask only if you cannot. Then tell the user where the run is, how to attach, where its hourly progress lines go, with the command to follow them, the path written out in full (e.g. `tail -f /path/to/work/runs/<run>/PULSE`),
   when the budget ends, and where the report will be (`models/autoports/<model>/REPORT.md`, with the spec next to
   it).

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
At the budget, or when the user asks you to stop, wrap up as `session.sh stop` asks the run to, and write `COST.md`
with `python3 bringup/run_cost.py --checkout <the folder this session started in>` (it reads that folder's
transcripts from `started_at` on). Nothing restarts this session if it exits: `claude --continue` resumes it.

## Supervising (detached)
After the launch, stay on as the supervisor (unless the user declines). Wait for the run's lines with
`bash $WORK/runs/$RUN/wait_pulse.sh $WORK/runs/$RUN attention` as a background shell command: it exits when a
line needs you (ATTENTION lines are copied into PULSE) or the run has finished; act on it and start it again. Not a
Monitor: a Monitor expires every 30 minutes and wakes you for nothing. The user follows the hourly lines in `PULSE`
themselves; only if they ask for them here, drop `attention` and post one short update per line. Post only the update itself, nothing about
the waiting. The user may turn off this session's "recap" lines with `/config` (Session recap); the run's session
has them off.
- **Hourly lines,** only if the user asked for them here: one short update each: hour of the budget, what changed
  since the last one (status line and commits), the latest speed or eval numbers, tokens so far.
- **Each ATTENTION line:** deal with it as you judge best, then tell the user what it was and what you did:
  - a dialog on the run's screen (a permission prompt or any other);
  - `still stalled`: nothing has moved for two hours, an hour after the watcher told the run. Look at its screen and
    transcripts, find what it waits on (a wait that never returns, a stuck subagent or command) and unblock it: tell
    the run what you found, or as a last resort end Claude so the watcher restarts it with its history;
  - Claude or its tmux session gone after 3 restarts: find why (journal, RAM, disk), fix what is outside the run, and
    restart it (`systemd-run --user --unit=bringup-$RUN --property=Type=forking --property=KillMode=none --collect
    bash $WORK/runs/$RUN/session.sh $WORK/runs/$RUN restore`) or end it.
  - `idle at its prompt … after the idle line`: the run stopped working with budget left. If its status line says it
    is done, end it early (`bash $WORK/runs/$RUN/session.sh $WORK/runs/$RUN stop`; the final summary follows on
    `run finished`); otherwise find why it stopped and get it going again;
  - a line saying the watcher already acted (Claude restarted, the session restored, a stalled run told): check a
    few minutes later that the run is moving again, and tell the user in one line; if a restart came from the
    out-of-memory guard, check RAM before it happens again.
  Apart from these, do not message the run about its work.
- **Stop on request:** `bash $WORK/runs/$RUN/session.sh $WORK/runs/$RUN stop`: the run gets 7 minutes to free the boards
  and update REPORT.md, then everything is closed (10 minutes at most; the budget end does the same with an hour).
- **The final `run finished` line:** read REPORT.md and COST.md and give the user a short summary: served tokens/s per
  user and time to first token, DRAM utilization, accuracy, eval scores against the card, hours and cost, what is
  open.
Closing this session stops the supervision, not the run or the watcher.

## Files
Each script starts with a comment saying what it does. `run.env.example`: the settings. `prep.sh`: build and
weights, once per host. `launch.sh`: checks, the run folder, the session and the watcher. `session.sh`: starts the
run's Claude session, or restarts it with its history. `watch.sh`: the watcher. `wait_pulse.sh`: the setup session's wait for the next PULSE line. `run_cost.py`: tokens, cost and hours
of a run, for its report and `COST.md`.
