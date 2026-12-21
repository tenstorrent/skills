# Launcher

The detached launch, after the `start-bringup` skill's setup: these scripts prepare a QB2 host and start the
bring-up in its own tmux session with a watcher, on the host they run on. The run reads none of these files.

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

## Supervising (detached)
If prep or launch fails, read the output, fix what you can and rerun; ask only if you cannot. Then tell the user
where the run is, how to attach, the command to follow its hourly lines (`tail -f /full/path/runs/<run>/PULSE`),
when the budget ends, and where the report will be (`models/autoports/<model>/REPORT.md`, the spec next to it).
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
